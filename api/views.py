import base64
import hmac
import json
import logging
import re

from rest_framework import status, generics, permissions, serializers
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.pagination import PageNumberPagination
from rest_framework.throttling import SimpleRateThrottle
from rest_framework_simplejwt.tokens import RefreshToken
from django.db import transaction
from django.db.models import Q, OuterRef, Subquery
from django.utils import timezone
from django.conf import settings
from django.http import HttpResponse
from .zego_token import get_zego_token
from datetime import timedelta
import cloudinary, cloudinary.uploader

from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

from .models import (
    User, Profile,
    Like, Match, Conversation,
    Message, Block, Report, Feedback, INTEREST_CHOICES, POSITION_CHOICES,
    Subscription, PLAN_CONFIG, PLAN_FEATURES, FREE_TRIAL_DAYS,
    ConversationUserState, Notification, DeviceToken,
)
from .serializers import (
    UserSerializer,
    RegisterSerializer, LoginSerializer,
    FirebaseAuthSerializer, TestPhoneLoginSerializer,
    ProfileSerializer, NearbyProfileSerializer,
    LikeSerializer, MatchSerializer,
    ConversationSerializer, MessageSerializer, DeleteMessageSerializer,
    BlockSerializer, ReportSerializer, FeedbackSerializer,
    SubscriptionSerializer, VerifyGooglePurchaseSerializer,
    NotificationSerializer, DeviceTokenSerializer,
    get_user_from_id,
)
from .utils import get_nearby_users, get_interest_suggestions, haversine_km
from .child_safety_page import CHILD_SAFETY_HTML
from .access import HasActiveAccess, user_has_access, ensure_trial
from . import google_play
from .notifications import notify_new_message, notify_new_match

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────
# CHAT DELETE HELPERS
# ─────────────────────────────────────────

def _broadcast_to_conversation(conv_id, payload):
    """
    Realtime event ko us conversation room ke connected WebSocket clients
    tak pahuchao. REST view se call hota hai (delete-for-everyone) taaki
    doosra user bhi turant apni screen pe update dekh sake, refresh kiye
    bina. Channel layer down ho ya na-configured ho toh silently skip —
    REST operation khud fail nahi honi chahiye sirf isliye ki live-push
    nahi ho paya (DB change toh ho hi chuka hai).
    """
    try:
        channel_layer = get_channel_layer()
        if channel_layer is not None:
            async_to_sync(channel_layer.group_send)(f"chat_{conv_id}", payload)
    except Exception:
        logger.exception("broadcast failed for conv_id=%s type=%s", conv_id, payload.get("type"))


def _unhide_conversation_for_recipient(conversation, sender):
    """
    Naya message aaya — agar receiver ne pehle ye chat 'delete' ki thi
    (apni list se hata di thi), toh wapas dikha do. WhatsApp jaisa hi
    behavior: delete ka matlab sirf "abhi ke liye hata do", naya message
    aane pe conversation phir se relevant ho jaati hai.
    """
    match     = conversation.match
    recipient = match.user2 if match.user1 == sender else match.user1
    ConversationUserState.objects.filter(
        conversation=conversation, user=recipient, is_hidden=True,
    ).update(is_hidden=False, hidden_at=None)


# ─────────────────────────────────────────
# HELPER
# ─────────────────────────────────────────

def get_tokens(user):
    refresh = RefreshToken.for_user(user)
    return {"refresh": str(refresh), "access": str(refresh.access_token)}

class FastPagination(PageNumberPagination):
    """Chhote pages = fast response. Query string: ?page=2&page_size=10"""
    page_size = 20
    page_size_query_param = "page_size"
    max_page_size = 50


class AuthBurstThrottle(SimpleRateThrottle):
    """
    ✅ PRODUCTION HARDENING: none of the auth endpoints (Firebase token
    exchange, test login, username/password login+register) had any rate
    limiting — they could be hit as fast as the network allows, which is
    an open door for OTP/credential brute-forcing and cheap DoS on the
    Firebase Admin SDK / DB. This is IP-based and hardcodes its own rate
    (via get_rate()) so it works even without a matching entry in
    settings.py's REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"].
    Tune the rate below (or move it into settings) once you have real
    traffic numbers.
    """
    scope = "auth_burst"
    rate = "15/min"

    def get_rate(self):
        return self.rate

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


# ─────────────────────────────────────────
# HEALTH
# ─────────────────────────────────────────

class HealthView(APIView):
    """
    Lightweight Health Check - Neon CU bachane ke liye
    Database check completely removed.
    Sirf yeh check karega ki Django app chal raha hai.
    """

    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return Response({
            "status": "ok",
            "timestamp": timezone.now().isoformat(),
            "checks": {
                "database": "skipped",   # ← Ab check nahi hoga
                "api": "ok"
            },
            "message": "API is running (Database check disabled to save Neon CU)",
            "version": "1.0.0",
        }, status=200)


# ─────────────────────────────────────────
# INTERESTS
# ─────────────────────────────────────────

class InterestsListView(APIView):
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        return Response({"interests": INTEREST_CHOICES})


class InterestSuggestionsView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def get(self, request):
        try:
            my_profile = request.user.profile
        except Profile.DoesNotExist:
            return Response({"results": []})
        if not my_profile.interests:
            return Response({"results": [], "message": "Add interests to get suggestions"})
        # ✅ BUG FIX: blocked users were previously not excluded from
        # suggestions (see utils.get_interest_suggestions) — now filtered
        # the same way Nearby/Search already do.
        blocked_ids = list(Block.objects.filter(
            blocker=request.user).values_list("blocked_id", flat=True))
        profiles = get_interest_suggestions(my_profile, limit=20, blocked_ids=blocked_ids)
        return Response({"results": NearbyProfileSerializer(
            profiles, many=True, context={"request": request}).data})


# ─────────────────────────────────────────
# AUTH — Phone OTP via Firebase
# ─────────────────────────────────────────
# Flutter app khud Firebase se OTP bhejta/verify karta hai (FirebaseAuth
# .verifyPhoneNumber + signInWithCredential). Uske baad Flutter yahan
# sirf Firebase ka ID token bhejta hai — hum usse verify karke apna JWT
# issue karte hain. Isliye ek hi endpoint kaafi hai (koi "send otp" /
# "verify otp" split backend mein nahi hai, wo kaam Firebase SDK khud
# app ke andar karta hai).

class FirebaseAuthView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes    = [AuthBurstThrottle]

    def post(self, request):
        s = FirebaseAuthSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user, is_new = s.get_or_create_user(s.validated_data)

        if not user.is_active:
            return Response({"error": "Account is disabled"}, status=403)

        profile_complete = hasattr(user, "profile") and user.profile.is_complete

        return Response({
            "tokens": get_tokens(user),
            "user": UserSerializer(user).data,
            "profile_complete": profile_complete,
            "is_new_user": is_new,
        })


class TestPhoneLoginView(APIView):
    """
    ⚠️ Sirf whitelisted test number (default +917678350760, OTP 123456)
    ke liye — Play Store review / QA taaki bina real SMS ke login kar
    sakein. Serializer khud hi phone match karke ye ensure karta hai ki
    baaki sab numbers is se login nahi kar sakte — unke liye normal
    FirebaseAuthView (real Firebase OTP) hi chalta rehta hai, bilkul
    pehle jaisa.
    """
    permission_classes = [permissions.AllowAny]
    throttle_classes    = [AuthBurstThrottle]

    def post(self, request):
        s = TestPhoneLoginSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user, is_new = s.get_or_create_user()

        if not user.is_active:
            return Response({"error": "Account is disabled"}, status=403)

        profile_complete = hasattr(user, "profile") and user.profile.is_complete

        return Response({
            "tokens": get_tokens(user),
            "user": UserSerializer(user).data,
            "profile_complete": profile_complete,
            "is_new_user": is_new,
        })


# ─────────────────────────────────────────
# AUTH — Username + Password
# ─────────────────────────────────────────

class RegisterView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes    = [AuthBurstThrottle]

    def post(self, request):
        s = RegisterSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user = s.save()

        return Response({
            "tokens": get_tokens(user),
            "user": UserSerializer(user).data,
            "profile_complete": hasattr(user, "profile") and user.profile.is_complete,
            "is_new_user": True,
        }, status=201)


class LoginView(APIView):
    permission_classes = [permissions.AllowAny]
    throttle_classes    = [AuthBurstThrottle]

    def post(self, request):
        s = LoginSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user = s.validated_data["user"]

        return Response({
            "tokens": get_tokens(user),
            "user": UserSerializer(user).data,
            "profile_complete": hasattr(user, "profile") and user.profile.is_complete,
            "is_new_user": False,
        })


class LogoutView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        try:
            RefreshToken(request.data["refresh"]).blacklist()
            return Response({"message": "Logged out"})
        except Exception:
            return Response({"error": "Invalid token"}, status=400)


# ─────────────────────────────────────────
# DELETE ACCOUNT  (Google Play: in-app account deletion)
# ─────────────────────────────────────────

def _cloudinary_public_id(photo_url):
    """
    "https://res.cloudinary.com/<cloud>/image/upload/v123/folder/name.jpg"
    → "folder/name". Cloudinary URL nahi hai toh None.
    """
    if not photo_url or "res.cloudinary.com" not in photo_url or "/upload/" not in photo_url:
        return None
    tail  = photo_url.split("/upload/", 1)[1].split("?", 1)[0]
    parts = tail.split("/")
    if parts and re.match(r"^v\d+$", parts[0]):   # version segment hata do
        parts = parts[1:]
    if not parts:
        return None
    return "/".join(parts).rsplit(".", 1)[0]


class AccountDeleteView(APIView):
    """
    DELETE /api/account/delete/

    User ka account + uska saara data permanently delete karta hai.
    Cascade se ye sab ud jaata hai: Profile, Likes, Matches, Conversations
    (aur unke Messages — dusre user ke liye bhi), Blocks, Reports, Feedback,
    DeviceTokens, Notifications, Subscriptions (DB rows).

    ⚠️ Google Play subscription yahan se cancel NAHI hoti — wo sirf user
    Play Store se cancel kar sakta hai (app dialog mein warning dikhata hai).
    """
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        user      = request.user
        user_id   = str(user.id)
        photo_url = None
        try:
            photo_url = user.profile.photo_url
        except Profile.DoesNotExist:
            pass

        # 1) Saare outstanding refresh tokens blacklist karo (best-effort) —
        #    user delete hone ke baad bhi koi purana token kaam na kare.
        try:
            from rest_framework_simplejwt.token_blacklist.models import (
                OutstandingToken, BlacklistedToken)
            for t in OutstandingToken.objects.filter(user=user):
                BlacklistedToken.objects.get_or_create(token=t)
        except Exception:
            logger.exception("token blacklist failed during account delete user=%s", user_id)

        # 2) Hard delete (ek transaction mein — aadha delete nahi hoga)
        with transaction.atomic():
            user.delete()

        # 3) Cloudinary photo hatao (best-effort — fail hua toh bhi account delete ho chuka)
        public_id = _cloudinary_public_id(photo_url)
        if public_id:
            try:
                cloudinary.uploader.destroy(public_id, invalidate=True)
            except Exception:
                logger.exception("cloudinary destroy failed public_id=%s", public_id)

        logger.info("account deleted user=%s", user_id)
        return Response({"message": "Account deleted"}, status=status.HTTP_200_OK)


# ─────────────────────────────────────────
# PHOTO UPLOAD
# ─────────────────────────────────────────

class PhotoUploadView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        photo_url  = request.data.get("photo_url")
        if photo_url:
            profile.photo_url = photo_url
            profile.save(update_fields=["photo_url"])
            # ✅ BUG FIX: photo yahan seedha save hota hai, ProfileSerializer
            # ke bahar — is_complete isliye recalculate karna zaroori hai,
            # warna "name+age+gender pehle se bhare the, sirf photo baaki
            # thi" wale user ka is_complete kabhi True nahi banta tha.
            profile.refresh_is_complete()
            return Response({"photo_url": photo_url})
        photo_file = request.FILES.get("photo")
        if not photo_file:
            return Response({"error": "photo or photo_url required"}, status=400)
        try:
            result = cloudinary.uploader.upload(
                photo_file,
                folder=f"dating_app/profiles/{request.user.id}",
                transformation=[
                    {"width": 800, "height": 800, "crop": "fill", "gravity": "face"},
                    {"quality": "auto", "fetch_format": "auto"},
                ],
            )
            url = result.get("secure_url")
            profile.photo_url = url
            profile.save(update_fields=["photo_url"])
            profile.refresh_is_complete()
            return Response({"photo_url": url})
        except Exception as e:
            return Response({"error": str(e)}, status=500)


# ─────────────────────────────────────────
# PROFILE
# ─────────────────────────────────────────

class ProfileView(APIView):
    permission_classes = [permissions.IsAuthenticated]
    parser_classes     = [JSONParser, MultiPartParser, FormParser]

    def get(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        return Response(ProfileSerializer(profile, context={"request": request}).data)

    def post(self, request):
        if hasattr(request.user, "profile"):
            return Response({"error": "Use PUT to update"}, status=400)
        s = ProfileSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        s.save(user=request.user)
        return Response(s.data, status=201)

    def put(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        s = ProfileSerializer(
            profile, data=request.data, partial=True,
            context={"request": request})
        s.is_valid(raise_exception=True)
        s.save()
        return Response(s.data)

    def patch(self, request):
        return self.put(request)


class OtherProfileView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def get(self, request, user_id):
        # ✅ FIX: get_user_from_id dono handle karta hai —
        # Profile.id (int, jo Nearby/Match serializers bhejte hain)
        # aur User.id (UUID) dono. Pehle sirf user__id=user_id se
        # direct lookup hoti thi, jo Profile.id ke liye fail ho jaati
        # thi aur "Profile not found" 404 aata tha.
        try:
            user = get_user_from_id(user_id)
        except serializers.ValidationError:
            return Response({"error": "Profile not found"}, status=404)

        try:
            profile = user.profile
        except Profile.DoesNotExist:
            return Response({"error": "Profile not found"}, status=404)

        data = dict(ProfileSerializer(profile, context={"request": request}).data)

        # 🔒 Doosre user ki location: exact coordinates kabhi nahi. Sirf approx
        # area (serializer se) + distance, aur wo bhi tab jab wo abhi Live ho
        # (Nearby jaisa hi rule). Offline user ki purani location chhupi rehti hai.
        my       = getattr(request.user, "profile", None)
        is_other = my is None or my.pk != profile.pk
        if is_other:
            if profile.is_live:
                if None not in (my and my.latitude, my and my.longitude,
                                profile.latitude, profile.longitude):
                    data["distance"] = haversine_km(
                        my.latitude, my.longitude,
                        profile.latitude, profile.longitude,
                    )
            else:
                data["area_label"] = ""

        return Response(data)


class LiveToggleView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        profile, _ = Profile.objects.get_or_create(user=request.user)
        go_live = request.data.get("is_live", True)
        if go_live:
            profile.go_live()
            return Response({"is_live": True, "live_since": profile.live_since,
                             "message": "You are now live!"})
        else:
            profile.go_offline()
            return Response({"is_live": False, "message": "You are now offline."})


# ─────────────────────────────────────────
# SEARCH
# ─────────────────────────────────────────

class SearchView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def get(self, request):
        query   = request.query_params.get("q", "").strip()
        gender  = request.query_params.get("gender", "").strip()
        min_age = request.query_params.get("min_age")
        max_age = request.query_params.get("max_age")
        if not query:
            return Response({"error": "q is required"}, status=400)

        blocked_ids = list(Block.objects.filter(
            blocker=request.user).values_list("blocked_id", flat=True))

        qs = Profile.objects.select_related("user").filter(
            user__is_active=True, is_complete=True,
        ).exclude(user=request.user).exclude(
            user__id__in=blocked_ids
        ).filter(Q(name__icontains=query) | Q(user__phone__icontains=query))

        if gender in ("M", "F", "O"):
            qs = qs.filter(gender=gender)
        if min_age:
            try: qs = qs.filter(age__gte=int(min_age))
            except ValueError: pass
        if max_age:
            try: qs = qs.filter(age__lte=int(max_age))
            except ValueError: pass

        return Response(ProfileSerializer(
            qs.order_by("name")[:30], many=True,
            context={"request": request}).data)


# ─────────────────────────────────────────
# NEARBY
# ─────────────────────────────────────────

class NearbyUsersView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def get(self, request):
        try:
            lat    = float(request.query_params.get("lat", 0))
            lng    = float(request.query_params.get("lng", 0))
            radius = float(request.query_params.get("radius", 10))
            radius = max(0.5, min(20.0, radius))
        except ValueError:
            return Response({"error": "Invalid coordinates"}, status=400)

        profile, _ = Profile.objects.get_or_create(user=request.user)
        # ✅ PERF / DB-cost: this endpoint is polled frequently (live
        # location updates). Previously it wrote lat/lng on EVERY call
        # even when the coordinates hadn't actually moved, burning a
        # write query (and Neon compute) for nothing. Now it only writes
        # when the location has meaningfully changed (~1m threshold).
        update_fields = []
        if (
            profile.latitude is None or profile.longitude is None
            or abs(profile.latitude - lat) > 1e-5
            or abs(profile.longitude - lng) > 1e-5
        ):
            profile.latitude  = lat
            profile.longitude = lng
            update_fields += ["latitude", "longitude"]

        # ✅ Approx area naam (client reverse-geocode karke bhejta hai).
        # Sirf tab likho jab badla ho — extra DB write na ho.
        area = " ".join((request.query_params.get("area") or "").split())[:80]
        if area and area != profile.area_label:
            profile.area_label = area
            update_fields.append("area_label")

        if update_fields:
            profile.save(update_fields=update_fields)

        blocked_ids = list(Block.objects.filter(
            blocker=request.user).values_list("blocked_id", flat=True))

        min_age      = request.query_params.get("min_age")
        max_age      = request.query_params.get("max_age")
        online_only  = request.query_params.get("online_only", "false").lower() == "true"
        position     = request.query_params.get("position")
        has_room_str = request.query_params.get("has_room")

        has_room = None
        if has_room_str == "true":  has_room = True
        if has_room_str == "false": has_room = False

        profiles = get_nearby_users(
            lat, lng, radius,
            exclude_user_id  = request.user.id,
            blocked_ids      = blocked_ids,
            only_live        = True,
            my_interests     = profile.interests or [],
            min_age          = int(min_age) if min_age else None,
            max_age          = int(max_age) if max_age else None,
            show_online_only = online_only,
            position         = position if position else None,
            has_room         = has_room,
        )
        return Response(NearbyProfileSerializer(
            profiles, many=True, context={"request": request}).data)


# ─────────────────────────────────────────
# LIKE / MATCH
# ─────────────────────────────────────────

class LikeView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def post(self, request):
        s = LikeSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        like = s.save()
        response_data = s.data
        if response_data.get("is_matched"):
            match = Match.objects.filter(
                user1__in=[request.user, like.receiver],
                user2__in=[request.user, like.receiver]
            ).first()
            if match and hasattr(match, "conversation"):
                response_data["conversation_id"] = match.conversation.id
                notify_new_match(match)
        return Response(response_data, status=201)


# ─────────────────────────────────────────
# START CONVERSATION — bina match/like ke kisi ko bhi message karo
# ─────────────────────────────────────────

class StartConversationView(APIView):
    """
    POST { "user_id": "<id>" } → get-or-create a conversation with that
    user, even if there's no mutual like/match. Reuses the existing
    Match/Conversation tables (Match ab sirf "do users ke beech connection"
    ka record hai, mutual-like hona zaroori nahi raha).
    """
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def post(self, request):
        other_id = request.data.get("user_id") or request.data.get("receiver_id")
        if not other_id:
            return Response({"error": "user_id required"}, status=400)

        other = get_user_from_id(other_id)

        if other == request.user:
            return Response({"error": "You can't message yourself"}, status=400)
        if not other.is_active:
            return Response({"error": "User not found"}, status=404)

        # Block check (dono taraf)
        if Block.objects.filter(
            Q(blocker=request.user, blocked=other) |
            Q(blocker=other, blocked=request.user)
        ).exists():
            return Response({"error": "Cannot message this user"}, status=403)

        u1, u2 = sorted([request.user, other], key=lambda u: str(u.id))
        match, _      = Match.objects.get_or_create(user1=u1, user2=u2)
        conversation, _ = Conversation.objects.get_or_create(match=match)

        return Response({"conversation_id": conversation.id}, status=200)


class MatchListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]
    serializer_class   = MatchSerializer
    pagination_class    = FastPagination

    def get_queryset(self):
        user = self.request.user
        # ✅ Single query with OR instead of two queries combined in Python
        # ✅ select_related pulls user1/user2 + their profiles + conversation
        #    in the SAME query — no extra query per row (fixes N+1)
        return (
            Match.objects
            .filter(Q(user1=user) | Q(user2=user))
            .select_related(
                "user1__profile", "user2__profile", "conversation",
            )
            .order_by("-created_at")
        )

    def get_serializer_context(self):
        return {"request": self.request}


# ─────────────────────────────────────────
# CHAT
# ─────────────────────────────────────────

class ConversationListView(generics.ListAPIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]
    serializer_class   = ConversationSerializer
    pagination_class    = FastPagination

    def get_queryset(self):
        user = self.request.user

        # ✅ "Delete chat" ki hui conversations list se chhupi rehti hain
        # (sirf is user ke liye — dusra user unaffected).
        hidden_ids = ConversationUserState.objects.filter(
            user=user, is_hidden=True,
        ).values_list("conversation_id", flat=True)

        # ✅ Last message ab ek Subquery se aata hai (annotate) —
        #    pehle har conversation ke liye ALAG query lagti thi (N+1),
        #    ab sab ek hi query mein aa jaata hai. "Delete for me" hue
        #    messages is user ke liye last-message preview mein bhi
        #    kabhi nahi aate.
        last_msg = (
            Message.objects.filter(conversation=OuterRef("pk"))
            .exclude(deleted_for=user)
            .order_by("-created_at")
        )

        return (
            Conversation.objects
            .filter(Q(match__user1=user) | Q(match__user2=user))
            .exclude(id__in=hidden_ids)
            .select_related(
                "match__user1__profile", "match__user2__profile",
            )
            .annotate(
                last_message_text       = Subquery(last_msg.values("text")[:1]),
                last_message_created_at = Subquery(last_msg.values("created_at")[:1]),
                last_message_sender_id  = Subquery(last_msg.values("sender_id")[:1]),
                last_message_is_read    = Subquery(last_msg.values("is_read")[:1]),
                last_message_id         = Subquery(last_msg.values("id")[:1]),
                last_message_is_deleted = Subquery(last_msg.values("is_deleted_for_everyone")[:1]),
            )
            .order_by("-created_at")
        )

    def get_serializer_context(self):
        user = self.request.user
        # ✅ "Clear chat" thresholds ek hi extra query mein le aao —
        # serializer ise per-row DB hit ke bina use karta hai.
        cleared_map = dict(
            ConversationUserState.objects
            .filter(user=user, cleared_at__isnull=False)
            .values_list("conversation_id", "cleared_at")
        )
        return {"request": self.request, "cleared_map": cleared_map}


class MessageListView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def _get_conv(self, request, conv_id):
        try:
            conv = Conversation.objects.select_related(
                "match__user1", "match__user2"
            ).get(id=conv_id)
        except Conversation.DoesNotExist:
            return None, Response({"error": "Not found"}, status=404)
        if request.user not in [conv.match.user1, conv.match.user2]:
            return None, Response({"error": "Not allowed"}, status=403)
        return conv, None

    def get(self, request, conv_id):
        conv, err = self._get_conv(request, conv_id)
        if err: return err

        state = ConversationUserState.objects.filter(
            conversation=conv, user=request.user
        ).first()

        # ✅ Chat khol rahe ho toh agar list se "delete" ki hui thi,
        # wapas dikha do — user active dekh raha hai isliye ab wo
        # relevant hai (WhatsApp jaisa hi behavior).
        if state and state.is_hidden:
            state.is_hidden = False
            state.hidden_at = None
            state.save(update_fields=["is_hidden", "hidden_at"])

        # ✅ select_related sender so serializer doesn't hit DB per message
        qs = conv.messages.select_related("sender").exclude(deleted_for=request.user)
        if state and state.cleared_at:
            qs = qs.filter(created_at__gt=state.cleared_at)
        msgs = list(qs.order_by("created_at"))

        # Mark unread as read in one UPDATE query using already-known ids
        # (pehle wala queryset do baar evaluate hota tha — DB pe 2x load)
        unread_ids = [m.id for m in msgs if not m.is_read and m.sender_id != request.user.id]
        if unread_ids:
            Message.objects.filter(id__in=unread_ids).update(is_read=True)
        return Response(MessageSerializer(msgs, many=True, context={"request": request}).data)

    def post(self, request, conv_id):
        conv, err = self._get_conv(request, conv_id)
        if err: return err
        s = MessageSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        message = s.save(conversation=conv, sender=request.user)
        # ✅ Naya message aaya — agar receiver ne pehle ye chat "delete"
        # ki thi (list se hata di thi), wapas dikha do.
        _unhide_conversation_for_recipient(conv, request.user)
        # ✅ In-app Notification row + real FCM push, dono ek saath
        notify_new_message(message)
        return Response(
            MessageSerializer(message, context={"request": request}).data,
            status=201,
        )


class MessageDeleteView(APIView):
    """
    DELETE /api/conversations/<conv_id>/messages/<message_id>/
    body: {"scope": "me" | "everyone"}   (default "me")

      - "me"       → sirf request.user ko is message ko dikhna band ho
                      jaata hai; dusra participant bilkul pehle jaisa
                      dekhta rehta hai.
      - "everyone" → sirf sender kar sakta hai, aur sirf ek chhoti
                      time-window ke andar (MESSAGE_DELETE_FOR_EVERYONE_
                      WINDOW). Message dono taraf "This message was
                      deleted" ban jaata hai aur connected WebSocket
                      clients ko turant broadcast ho jaata hai.
    """
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def delete(self, request, conv_id, message_id):
        try:
            conv = Conversation.objects.select_related(
                "match__user1", "match__user2"
            ).get(id=conv_id)
        except Conversation.DoesNotExist:
            return Response({"error": "Not found"}, status=404)
        if request.user not in [conv.match.user1, conv.match.user2]:
            return Response({"error": "Not allowed"}, status=403)

        try:
            message = conv.messages.get(id=message_id)
        except Message.DoesNotExist:
            return Response({"error": "Message not found"}, status=404)

        s = DeleteMessageSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        scope = s.validated_data["scope"]

        if scope == "everyone":
            if not message.can_delete_for_everyone(request.user):
                return Response(
                    {"error": "This message can no longer be deleted for everyone"},
                    status=400,
                )
            message.soft_delete_for_everyone(request.user)
            _broadcast_to_conversation(conv_id, {
                "type":       "message_deleted",
                "id":         message.id,
                "scope":      "everyone",
                "deleted_by": str(request.user.id),
            })
        else:
            message.deleted_for.add(request.user)

        return Response(status=204)


class ConversationClearView(APIView):
    """
    POST /api/conversations/<conv_id>/clear/
    Sirf request.user ke liye ab tak ke saare messages hide kar do —
    naye messages aane par chat phir se normal dikhti hai. Dusra
    participant bilkul unaffected rehta hai.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, conv_id):
        try:
            conv = Conversation.objects.select_related(
                "match__user1", "match__user2"
            ).get(id=conv_id)
        except Conversation.DoesNotExist:
            return Response({"error": "Not found"}, status=404)
        if request.user not in [conv.match.user1, conv.match.user2]:
            return Response({"error": "Not allowed"}, status=403)

        ConversationUserState.objects.update_or_create(
            conversation=conv, user=request.user,
            defaults={"cleared_at": timezone.now()},
        )
        return Response({"message": "Chat cleared"}, status=200)


class ConversationDeleteView(APIView):
    """
    DELETE /api/conversations/<conv_id>/
    Chat list se hata do — sirf request.user ke liye. Match/Conversation
    record kabhi delete nahi hota (dusre user ka data safe rehta hai),
    aur agar dusra user naya message bhejta hai toh ye wapas list mein
    dikhne lagegi.
    """
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, conv_id):
        try:
            conv = Conversation.objects.select_related(
                "match__user1", "match__user2"
            ).get(id=conv_id)
        except Conversation.DoesNotExist:
            return Response({"error": "Not found"}, status=404)
        if request.user not in [conv.match.user1, conv.match.user2]:
            return Response({"error": "Not allowed"}, status=403)

        ConversationUserState.objects.update_or_create(
            conversation=conv, user=request.user,
            defaults={"is_hidden": True, "hidden_at": timezone.now()},
        )
        return Response(status=204)


# ─────────────────────────────────────────
# NOTIFICATIONS
# ─────────────────────────────────────────

class NotificationListView(generics.ListAPIView):
    """GET /api/notifications/ — sabse naya pehle. Notification screen
    isi se populate hoti hai."""
    permission_classes = [permissions.IsAuthenticated]
    serializer_class    = NotificationSerializer
    pagination_class    = FastPagination

    def get_queryset(self):
        return (
            Notification.objects
            .filter(recipient=self.request.user)
            .select_related("actor__profile", "conversation", "match")
        )


class NotificationUnreadCountView(APIView):
    """GET /api/notifications/unread-count/ — home screen ke bell icon
    pe badge dikhane ke liye (lightweight, message list nahi laata)."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        count = Notification.objects.filter(
            recipient=request.user, is_read=False
        ).count()
        return Response({"unread_count": count})


class NotificationMarkReadView(APIView):
    """POST /api/notifications/<id>/read/ — ek notification read mark karo
    (list mein tap karne par)."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, notif_id):
        updated = Notification.objects.filter(
            id=notif_id, recipient=request.user
        ).update(is_read=True)
        if not updated:
            return Response({"error": "Not found"}, status=404)
        return Response(status=204)


class NotificationMarkAllReadView(APIView):
    """POST /api/notifications/mark-all-read/ — notification screen khulte
    hi (ya "mark all read" button se) saari unread ko ek saath clear karo."""
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        Notification.objects.filter(
            recipient=request.user, is_read=False
        ).update(is_read=True)
        return Response(status=204)


class DeviceTokenView(APIView):
    """
    POST   /api/notifications/device-token/  — FCM token register karo
           (app start pe, aur token refresh hone par).
    DELETE /api/notifications/device-token/  — logout ke waqt token
           hata do (is device pe ab isi user ko push nahi jaana chahiye).
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        s = DeviceTokenSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        # ✅ token unique hai — agar wahi device kisi aur account se
        # pehle registered tha (logout → dusre number se login), isi
        # row ka owner badal do taaki purane account ko push na jaaye.
        DeviceToken.objects.update_or_create(
            token=s.validated_data["token"],
            defaults={
                "user":     request.user,
                "platform": s.validated_data["platform"],
            },
        )
        return Response(status=204)

    def delete(self, request):
        token = request.data.get("token")
        if token:
            DeviceToken.objects.filter(token=token, user=request.user).delete()
        return Response(status=204)


# ─────────────────────────────────────────
# BLOCK / REPORT
# ─────────────────────────────────────────

class BlockView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        blocks = Block.objects.filter(
            blocker=request.user).select_related("blocked__profile")
        data = []
        for b in blocks:
            try:
                data.append({"user_id": str(b.blocked.id),
                             "name": b.blocked.profile.name,
                             "blocked_at": b.created_at})
            except Profile.DoesNotExist:
                data.append({"user_id": str(b.blocked.id),
                             "name": b.blocked.phone,
                             "blocked_at": b.created_at})
        return Response(data)

    def post(self, request):
        s = BlockSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        s.save()
        return Response({"message": "User blocked"}, status=201)

    def delete(self, request, user_id):
        deleted, _ = Block.objects.filter(
            blocker=request.user, blocked_id=user_id).delete()
        if deleted:
            return Response({"message": "User unblocked"})
        return Response({"error": "Block not found"}, status=404)


class ReportView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        s = ReportSerializer(data=request.data, context={"request": request})
        s.is_valid(raise_exception=True)
        s.save()
        return Response({"message": "Report submitted"}, status=201)


class FeedbackThrottle(SimpleRateThrottle):
    """Per-user limit so the feedback endpoint can't be spammed."""
    scope = "feedback"
    rate  = "10/hour"

    def get_rate(self):
        return self.rate

    def get_cache_key(self, request, view):
        ident = request.user.pk if request.user and request.user.is_authenticated \
            else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class FeedbackView(APIView):
    """POST /api/feedback/ — in-app feedback / safety concern (no other user needed)."""
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes   = [FeedbackThrottle]

    def post(self, request):
        s = FeedbackSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        s.save(user=request.user)
        return Response({"message": "Feedback submitted"}, status=201)


# ─────────────────────────────────────────
# CHILD SAFETY STANDARDS  (public page — Play Console wale index.html jaisa hi)
# ─────────────────────────────────────────

class ChildSafetyStandardsView(APIView):
    """GET /api/child-safety/ — public, login ki zaroorat nahi."""
    permission_classes     = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        return HttpResponse(CHILD_SAFETY_HTML, content_type="text/html; charset=utf-8")


# ─────────────────────────────────────────
# SUBSCRIPTION  (7-day free trial + Google Play Billing)
# ─────────────────────────────────────────

class SubscriptionPlansView(APIView):
    """Public — paywall loads this; real prices come from Play on the device."""
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        plans = [
            {
                "id":            key,
                "product_id":    cfg["product_id"],
                "label":         cfg["label"],
                "price_inr":     cfg["price_inr"],      # display fallback only
                "duration_days": cfg["duration_days"],
                "tag":           cfg["tag"],
                "features":      PLAN_FEATURES,
            }
            for key, cfg in PLAN_CONFIG.items()
        ]
        return Response({"plans": plans, "free_trial_days": FREE_TRIAL_DAYS})


# Play se kitni der baad dobara poochna hai (jab tak user ke paas access hai).
# RTDN (Pub/Sub) set na ho ya late aaye, tab bhi refund / revoke / expiry
# ~10 min mein pakad li jaati hai.
PLAY_RESYNC_AFTER = timedelta(minutes=10)


def _refresh_play_subscription(user, has_access):
    """
    ✅ EXPIRY FIX: pehle Google se tabhi poochte the jab access NAHI tha.
    Isliye refund / revoke / cancel-with-immediate-expiry (aur RTDN na aane
    par har change) DB mein "paid" hi rehta tha jab tak purani expires_at
    nahi aati. Ab access hone par bhi (PLAY_RESYNC_AFTER ke baad) re-sync.
    """
    now = timezone.now()
    base = Subscription.objects.filter(
        user=user, source="google_play", google_purchase_token__isnull=False)

    if has_access:
        target = (base.filter(status="paid", expires_at__gt=now)
                  .order_by("-expires_at").first())
        if target is None or now - target.updated_at < PLAY_RESYNC_AFTER:
            return has_access
    else:
        # Shayad Play ne renew kar diya aur RTDN abhi nahi aaya.
        target = base.order_by("-created_at").first()
        if target is None:
            return has_access

    try:
        google_play.sync_purchase(target.google_purchase_token, user=user)
    except google_play.GooglePlayError as e:
        logger.info("Play re-sync skipped for user %s: %s", user.id, e)
    except Exception:
        # status endpoint kabhi 500 na de — app lock/unlock isi par chalta hai
        logger.exception("Play re-sync crashed for user %s", user.id)
    return user_has_access(user)


class SubscriptionStatusView(APIView):
    """
    App calls this on login / app-resume. First call for a brand-new user
    also starts their free trial (user_has_access → ensure_trial).
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        has_access = user_has_access(request.user)
        has_access = _refresh_play_subscription(request.user, has_access)

        sub = request.user.active_subscription
        return Response({
            "has_access":     has_access,
            "is_premium":     sub is not None and not sub.is_trial,
            "subscription":   SubscriptionSerializer(sub).data if sub else None,
            "has_used_trial": Subscription.objects.filter(
                user=request.user, is_trial=True).exists(),
            "trial_days":     FREE_TRIAL_DAYS,
        })


class VerifyGooglePurchaseView(APIView):
    """
    App → POST {purchase_token, product_id} right after Play Billing says
    "purchased" (or on restore). We re-check with Google; only then is the
    row marked paid.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        s = VerifyGooglePurchaseSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        try:
            sub, parsed = google_play.sync_purchase(
                s.validated_data["purchase_token"], user=request.user)
        except google_play.GooglePlayError as e:
            return Response({"error": str(e)}, status=400)
        except Exception:
            logger.exception("Play verify crashed")
            return Response(
                {"error": "Could not verify the purchase right now. "
                          "Please tap Restore purchase in a minute."},
                status=503)

        if sub is None or not parsed["entitled"]:
            if parsed.get("state") == "SUBSCRIPTION_STATE_PENDING":
                msg = ("Your payment is still pending with Google Play. "
                       "Premium will start automatically once it completes.")
            else:
                msg = "Purchase is not active (expired or refunded)."
            return Response({"error": msg}, status=400)

        return Response({
            "message":      "Subscription activated!",
            "subscription": SubscriptionSerializer(sub).data,
        })


class GooglePlayRTDNView(APIView):
    """
    Pub/Sub PUSH endpoint for Play "Real-time developer notifications".
    Cloud Console → Pub/Sub → subscription → Push URL:
        https://<host>/api/subscriptions/google/rtdn/?token=<GOOGLE_PLAY_RTDN_TOKEN>
    Handles renew / cancel / expire / hold / refund by re-syncing from Google.
    """
    permission_classes     = [permissions.AllowAny]
    authentication_classes = []

    def post(self, request):
        expected = getattr(settings, "GOOGLE_PLAY_RTDN_TOKEN", "")
        given    = request.query_params.get("token", "")
        if not expected or not hmac.compare_digest(expected, given):
            return Response(status=403)

        try:
            raw     = request.data["message"]["data"]
            payload = json.loads(base64.b64decode(raw).decode("utf-8"))
        except Exception:
            return Response(status=400)

        if payload.get("packageName") != settings.GOOGLE_PLAY_PACKAGE_NAME:
            return Response(status=200)        # not ours — ack & ignore

        token = (
            (payload.get("subscriptionNotification") or {}).get("purchaseToken")
            or (payload.get("voidedPurchaseNotification") or {}).get("purchaseToken")
        )
        if not token:                          # testNotification etc.
            return Response(status=200)

        try:
            google_play.sync_purchase(token)
        except google_play.GooglePlayError:
            logger.exception("RTDN sync failed")
            return Response(status=500)        # Pub/Sub will retry
        return Response(status=200)


class ZegoTokenView(APIView):
    """
    GET /api/zego/token/
 
    Voice/video call shuru karne se THEEK PEHLE Flutter app yahan se ek
    fresh ZegoCloud RTC token maangta hai. Har baar naya token generate
    hota hai (server par kuch store nahi hota — stateless), isliye har
    call attempt ke pehle ise call karna safe aur sahi tareeka hai.
 
    ✅ Security: ZEGO_SERVER_SECRET sirf yahan, server par use hota hai —
    client ko kabhi nahi bheja jaata. Client ko sirf ye short-lived token
    milta hai jismein already current user ka ID embed hai, isliye koi
    user doosre ke naam se call join nahi kar sakta.
    """
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]
 
    def get(self, request):
        try:
            token = get_zego_token(str(request.user.id))
        except Exception:
            logger.exception("Zego token generation failed for user_id=%s", request.user.id)
            return Response(
                {"detail": "Couldn't generate the call token. Please check the server configuration."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response({
            "app_id":  int(settings.ZEGO_APP_ID),
            "user_id": str(request.user.id),
            "token":   token,
        })
from django.urls import path
from .voice import VoiceUploadURLView, VoicePlayURLView
from rest_framework_simplejwt.views import TokenRefreshView
from .views import (
    HealthView,
    InterestsListView, InterestSuggestionsView,
    FirebaseAuthView, TestPhoneLoginView, LogoutView,
    RegisterView, LoginView, ZegoTokenView,
    ProfileView, OtherProfileView,
    PhotoUploadView, LiveToggleView,
    SearchView, NearbyUsersView,
    LikeView, MatchListView,
    AccountDeleteView, ChildSafetyStandardsView,
    ConversationListView, MessageListView, StartConversationView,
    MessageDeleteView, ConversationClearView, ConversationDeleteView,
    NotificationListView, NotificationUnreadCountView,
    NotificationMarkReadView, NotificationMarkAllReadView, DeviceTokenView,
    BlockView, ReportView, FeedbackView,
    SubscriptionPlansView, SubscriptionStatusView,
    VerifyGooglePurchaseView, GooglePlayRTDNView,
)

urlpatterns = [
    path("health/",                HealthView.as_view(),            name="health"),

    # ── AUTH (Phone OTP via Firebase) ──
    path("auth/firebase/",         FirebaseAuthView.as_view(),      name="firebase-auth"),
    path("auth/test-login/",       TestPhoneLoginView.as_view(),    name="test-login"),
    path("auth/logout/",           LogoutView.as_view(),            name="logout"),
    path("auth/token/refresh/",    TokenRefreshView.as_view(),      name="token-refresh"),

    # ── AUTH (Username + Password) ──
    path("auth/register/",         RegisterView.as_view(),          name="register"),
    path("auth/login/",            LoginView.as_view(),             name="login"),

    # ── ACCOUNT ──
    path("account/delete/",        AccountDeleteView.as_view(),     name="account-delete"),

    # ── PROFILE ──
    path("profile/",               ProfileView.as_view(),           name="my-profile"),
    path("profile/upload-photo/",  PhotoUploadView.as_view(),       name="upload-photo"),
    path("profile/live/",          LiveToggleView.as_view(),        name="live-toggle"),
    path("profile/<str:user_id>/", OtherProfileView.as_view(),      name="other-profile"),

    # ── INTERESTS ──
    path("interests/",             InterestsListView.as_view(),     name="interests-list"),
    path("interests/suggestions/", InterestSuggestionsView.as_view(),name="interest-suggestions"),

    # ── SEARCH + NEARBY ──
    path("search/",                SearchView.as_view(),            name="search"),
    path("nearby/",                NearbyUsersView.as_view(),       name="nearby-users"),

    # ── LIKE / MATCH ──
    path("like/",                  LikeView.as_view(),              name="like"),
    path("matches/",               MatchListView.as_view(),         name="match-list"),

    # ── CHAT ──
    path("conversations/",         ConversationListView.as_view(),  name="conversation-list"),
    path("conversations/start/",   StartConversationView.as_view(), name="start-conversation"),
    path("conversations/<int:conv_id>/messages/", MessageListView.as_view(), name="message-list"),
    path("conversations/<int:conv_id>/messages/<int:message_id>/", MessageDeleteView.as_view(), name="message-delete"),
    path("conversations/<int:conv_id>/clear/",     ConversationClearView.as_view(),  name="conversation-clear"),
    path("conversations/<int:conv_id>/",           ConversationDeleteView.as_view(), name="conversation-delete"),

    path("conversations/<int:conv_id>/voice/upload-url/", VoiceUploadURLView.as_view(), name="voice-upload"),
    path("conversations/<int:conv_id>/voice/<int:message_id>/", VoicePlayURLView.as_view(), name="voice-play"),

    # ── BLOCK / REPORT ──
    path("block/",                 BlockView.as_view(),             name="block"),
    path("block/<str:user_id>/",   BlockView.as_view(),             name="unblock"),
    path("report/",                ReportView.as_view(),            name="report"),
    path("feedback/",              FeedbackView.as_view(),          name="feedback"),
    path("child-safety/",          ChildSafetyStandardsView.as_view(), name="child-safety"),

    # ── SUBSCRIPTION / GOOGLE PLAY ──
    path("subscriptions/plans/",         SubscriptionPlansView.as_view(),   name="subscription-plans"),
    path("subscriptions/status/",        SubscriptionStatusView.as_view(),  name="subscription-status"),
    path("subscriptions/google/verify/", VerifyGooglePurchaseView.as_view(), name="subscription-google-verify"),
    path("subscriptions/google/rtdn/",   GooglePlayRTDNView.as_view(),      name="subscription-google-rtdn"),

    # ── NOTIFICATIONS ──
    path("notifications/",                      NotificationListView.as_view(),       name="notification-list"),
    path("notifications/unread-count/",         NotificationUnreadCountView.as_view(), name="notification-unread-count"),
    path("notifications/mark-all-read/",        NotificationMarkAllReadView.as_view(), name="notification-mark-all-read"),
    path("zego/token/", ZegoTokenView.as_view(), name="zego-token"),
    path("notifications/<int:notif_id>/read/",  NotificationMarkReadView.as_view(),    name="notification-mark-read"),
    path("notifications/device-token/",         DeviceTokenView.as_view(),             name="device-token"),
]
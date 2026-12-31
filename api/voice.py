"""Voice messages: S3 presigned upload + presigned playback (bucket private rehta hai)."""
import os
import uuid

import boto3
from botocore.config import Config
from django.db.models import Q
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from .access import HasActiveAccess
from .models import Block, Conversation, ConversationUserState, Message

REGION = os.environ.get("AWS_REGION", "ap-southeast-2")
BUCKET = os.environ.get("AWS_VOICE_BUCKET", "")
MAX_BYTES = 3 * 1024 * 1024  # 2 min @ 64kbps ≈ 1 MB


def _s3():
    # Keys code mein nahi: EC2 IAM Role se apne aap milti hain
    return boto3.client(
        "s3", region_name=REGION,
        endpoint_url=f"https://s3.{REGION}.amazonaws.com",
        config=Config(signature_version="s3v4"),
    )


def _get_conv(user, conv_id):
    conv = Conversation.objects.select_related(
        "match__user1", "match__user2").filter(id=conv_id).first()
    if conv and user in (conv.match.user1, conv.match.user2):
        return conv
    return None


class VoiceUploadURLView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def post(self, request, conv_id):
        conv = _get_conv(request.user, conv_id)
        if not conv:
            return Response({"error": "Not allowed"}, status=403)
        u1, u2 = conv.match.user1, conv.match.user2
        if Block.objects.filter(Q(blocker=u1, blocked=u2) | Q(blocker=u2, blocked=u1)).exists():
            return Response({"error": "Blocked"}, status=403)
        key = f"voice/conv_{conv_id}/{request.user.id}/{uuid.uuid4().hex}.m4a"
        post = _s3().generate_presigned_post(
            BUCKET, key,
            Fields={"Content-Type": "audio/mp4"},
            Conditions=[{"Content-Type": "audio/mp4"},
                        ["content-length-range", 1, MAX_BYTES]],
            ExpiresIn=300,
        )
        return Response({"url": post["url"], "fields": post["fields"], "key": key})


class VoicePlayURLView(APIView):
    permission_classes = [permissions.IsAuthenticated, HasActiveAccess]

    def get(self, request, conv_id, message_id):
        conv = _get_conv(request.user, conv_id)
        if not conv:
            return Response({"error": "Not allowed"}, status=403)
        msg = Message.objects.filter(
            id=message_id, conversation=conv, is_deleted_for_everyone=False,
        ).exclude(deleted_for=request.user).first()
        state = ConversationUserState.objects.filter(
            conversation=conv, user=request.user).first()
        cleared = msg and state and state.cleared_at and msg.created_at <= state.cleared_at
        parts = msg.text.split("|") if msg else []
        # Key usi chat aur usi sender ki honi chahiye (fake key block)
        if (cleared or len(parts) != 3 or parts[0] != "VOICE"
                or not parts[2].startswith(f"voice/conv_{conv_id}/{msg.sender_id}/")):
            return Response({"error": "Not found"}, status=404)
        url = _s3().generate_presigned_url(
            "get_object", Params={"Bucket": BUCKET, "Key": parts[2]}, ExpiresIn=3600)
        return Response({"url": url})
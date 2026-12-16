from __future__ import annotations

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from .broadcast import group_name


class MonitorConsumer(AsyncJsonWebsocketConsumer):
    """Live feed for the faculty monitor. Read-only: actions go through POST views."""

    async def connect(self):
        self.exam_id = int(self.scope["url_route"]["kwargs"]["exam_id"])
        if not await self._allowed():
            await self.close(code=4403)
            return
        self.group = group_name(self.exam_id)
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()

    async def disconnect(self, code):
        if hasattr(self, "group"):
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def receive_json(self, content, **kwargs):
        # Clients only listen.
        return

    @database_sync_to_async
    def _allowed(self) -> bool:
        from .models import Exam

        user = self.scope.get("user")
        if user is None or not user.is_authenticated or not user.is_staff_member:
            return False
        from .permissions import RUN, exam_allowed

        exam = Exam.objects.filter(pk=self.exam_id, college_id=user.college_id).first()
        return exam is not None and exam_allowed(user, exam, RUN)

    async def monitor_row(self, event):
        await self.send_json({"type": "row", "row": event["row"]})

    async def monitor_alert(self, event):
        await self.send_json({"type": "alert", "message": event["message"], "student": event.get("student")})

"""
title: View Image
description: Lets the model see an image from the chat (such as one generate_image or edit_image just made) so it can check its own work.
version: 0.1.0
"""

import base64
import mimetypes
import re

from pydantic import BaseModel, Field


class Tools:
    class Valves(BaseModel):
        max_bytes: int = Field(
            default=20 * 1024 * 1024,
            description="Largest image passed to the model, in bytes",
        )

    def __init__(self):
        self.valves = self.Valves()

    async def view_image(self, image: str, __user__: dict = None) -> str:
        """
        Look at an image yourself. After generate_image or edit_image, call this on the result and
        compare it with what was asked. If it falls short, improve the prompt and generate (or edit)
        again, then look again; after a few rounds, or once it is right, show it to the user and ask
        only what you need them to decide.
        :param image: The image's url or file id, as generate_image or edit_image returned it (e.g. /api/v1/files/<id>/content)
        """
        from open_webui.models.files import Files
        from open_webui.storage.provider import Storage

        match = re.search(r"/files/([^/?#]+)", image)
        file_id = match.group(1) if match else image.strip()
        file = await Files.get_file_by_id(file_id)
        if not file or not file.path:
            return "Error: no such file"

        user = __user__ or {}
        if file.user_id != user.get("id") and user.get("role") != "admin":
            return "Error: that file belongs to someone else"

        content_type = (
            (file.meta or {}).get("content_type")
            or mimetypes.guess_type(file.filename or "")[0]
            or ""
        )
        if not content_type.startswith("image/"):
            return f"Error: {content_type or 'unknown type'} is not an image"

        with open(Storage.get_file(file.path), "rb") as f:
            data = f.read(self.valves.max_bytes + 1)
        if len(data) > self.valves.max_bytes:
            return "Error: image too large to view"

        # Open WebUI turns a data URI result into an image the model sees.
        return f"data:{content_type};base64,{base64.b64encode(data).decode()}"

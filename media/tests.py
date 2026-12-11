"""Acceptance tests for media type, signature and size validation."""

import hashlib
from io import BytesIO
from pathlib import Path
import shutil
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image

from . import validators
from .models import MediaFile


User = get_user_model()
TEST_MEDIA_ROOT = Path(tempfile.mkdtemp(prefix="competition-club-media-"))


def png_upload(name="club.png"):
    stream = BytesIO()
    Image.new("RGB", (4, 4), color="#2255aa").save(stream, format="PNG")
    return SimpleUploadedFile(name, stream.getvalue(), content_type="image/png")


def mp4_upload(name="club.mp4"):
    return SimpleUploadedFile(
        name,
        b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00" + b"video-data",
        content_type="video/mp4",
    )


def pdf_upload(name="notice.pdf", body=b"%PDF-1.4\n%%EOF\n"):
    return SimpleUploadedFile(name, body, content_type="application/pdf")


@override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
class MediaValidationAcceptanceTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEST_MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.user = User.objects.create_superuser(
            username="media-admin",
            password="Admin-Password-123!",
        )

    def test_valid_image_is_saved_with_size_and_kind(self):
        media = MediaFile.objects.create(
            file=png_upload(),
            kind=MediaFile.IMAGE,
            caption="社团标志",
            uploader=self.user,
        )

        self.assertTrue(media.file.name.startswith("uploads/"))
        self.assertEqual(media.kind, MediaFile.IMAGE)
        self.assertGreater(media.file_size, 0)
        self.assertGreaterEqual(media.size_in_mb, 0)
        self.assertTrue(Path(media.file.path).exists())

    def test_saved_file_records_its_sha256(self):
        """媒体库走后台的上传口，落盘时同样留下指纹。"""
        upload = png_upload()
        payload = upload.read()
        upload.seek(0)

        media = MediaFile.objects.create(
            file=upload,
            kind=MediaFile.IMAGE,
            caption="社团标志",
            uploader=self.user,
        )

        self.assertEqual(media.sha256, hashlib.sha256(payload).hexdigest())

    def test_valid_mp4_is_saved(self):
        media = MediaFile.objects.create(
            file=mp4_upload(),
            kind=MediaFile.VIDEO,
            uploader=self.user,
        )

        self.assertEqual(media.kind, MediaFile.VIDEO)
        self.assertTrue(Path(media.file.path).exists())

    def test_valid_pdf_is_saved(self):
        media = MediaFile.objects.create(
            file=pdf_upload(),
            kind=MediaFile.PDF,
            uploader=self.user,
        )

        self.assertEqual(media.kind, MediaFile.PDF)
        self.assertGreater(media.file_size, 0)
        self.assertTrue(Path(media.file.path).exists())

    def test_invalid_pdf_signature_is_rejected(self):
        media = MediaFile(
            file=SimpleUploadedFile(
                "fake.pdf",
                b"this is not a real pdf",
                content_type="application/pdf",
            ),
            kind=MediaFile.PDF,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            media.save()

    def test_pdf_header_requires_a_version(self):
        media = MediaFile(
            file=pdf_upload(body=b"%PDF-\n%%EOF\n"),
            kind=MediaFile.PDF,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            media.save()

    def test_pdf_extension_must_match_selected_kind(self):
        image_as_pdf = MediaFile(
            file=png_upload("image.png"),
            kind=MediaFile.PDF,
            uploader=self.user,
        )
        pdf_as_image = MediaFile(
            file=pdf_upload(),
            kind=MediaFile.IMAGE,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            image_as_pdf.save()
        with self.assertRaises(ValidationError):
            pdf_as_image.save()

    def test_pdf_mime_type_must_match_selected_kind(self):
        media = MediaFile(
            file=SimpleUploadedFile(
                "notice.pdf",
                b"%PDF-1.4\n%%EOF\n",
                content_type="text/plain",
            ),
            kind=MediaFile.PDF,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            media.save()

    def test_oversized_pdf_is_rejected(self):
        # 真实上限 50 MB；把上限压低到 1 MB，测的是判断本身而不是写盘速度。
        with patch.object(validators, "PDF_MAX_BYTES", 1024 * 1024):
            media = MediaFile(
                file=pdf_upload(body=b"%PDF-" + b"0" * (1024 * 1024)),
                kind=MediaFile.PDF,
                uploader=self.user,
            )

            with self.assertRaises(ValidationError) as context:
                media.save()

        self.assertIn("不能超过 1 MB", str(context.exception))

    def test_invalid_extension_is_rejected(self):
        media = MediaFile(
            file=SimpleUploadedFile(
                "payload.exe",
                b"not-media",
                content_type="application/octet-stream",
            ),
            kind=MediaFile.IMAGE,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            media.save()

    def test_invalid_image_signature_is_rejected(self):
        media = MediaFile(
            file=SimpleUploadedFile(
                "fake.png",
                b"this is not a real png",
                content_type="image/png",
            ),
            kind=MediaFile.IMAGE,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            media.save()

    def test_image_and_video_extensions_must_match_selected_kind(self):
        image_as_video = MediaFile(
            file=png_upload("image.png"),
            kind=MediaFile.VIDEO,
            uploader=self.user,
        )
        video_as_image = MediaFile(
            file=mp4_upload("video.mp4"),
            kind=MediaFile.IMAGE,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            image_as_video.save()
        with self.assertRaises(ValidationError):
            video_as_image.save()

    def test_invalid_video_signature_is_rejected(self):
        media = MediaFile(
            file=SimpleUploadedFile(
                "fake.mp4",
                b"not-an-mp4",
                content_type="video/mp4",
            ),
            kind=MediaFile.VIDEO,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            media.save()

    def test_mime_type_must_match_selected_kind(self):
        media = MediaFile(
            file=SimpleUploadedFile(
                "image.png",
                png_upload().read(),
                content_type="video/mp4",
            ),
            kind=MediaFile.IMAGE,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError):
            media.save()

    def test_oversized_image_is_rejected(self):
        oversized = SimpleUploadedFile(
            "large.png",
            b"0" * (10 * 1024 * 1024 + 1),
            content_type="image/png",
        )
        media = MediaFile(
            file=oversized,
            kind=MediaFile.IMAGE,
            uploader=self.user,
        )

        with self.assertRaises(ValidationError) as context:
            media.save()

        self.assertIn("不能超过 10 MB", str(context.exception))

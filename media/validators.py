"""Validation rules for uploaded images, videos and PDFs."""

import re

from django.core.exceptions import ValidationError

from core.uploads import file_extension, reset_file_position, validate_image_upload


IMAGE = "image"
VIDEO = "video"
PDF = "pdf"
VIDEO_EXTENSIONS = {"mp4", "webm"}
IMAGE_MAX_BYTES = 10 * 1024 * 1024
VIDEO_MAX_BYTES = 500 * 1024 * 1024
#: PDF 多为扫描件或图纸，比配图大、比视频小。上限同时受 Nginx
#: ``client_max_body_size``（520 MB）约束，但这里先按「一个附件」的合理体积收口。
PDF_MAX_BYTES = 50 * 1024 * 1024


def _declared_content_type(uploaded_file):
    """浏览器声明的 MIME：字段可能挂在文件对象上，也可能在外层。"""
    return (
        getattr(uploaded_file, "content_type", "")
        or getattr(getattr(uploaded_file, "file", None), "content_type", "")
        or ""
    )


def _validate_pdf(uploaded_file):
    """PDF 的三道关：扩展名、大小、MIME，最后按文件头确认不是改了名的别的东西。

    文件头允许出现在前 1024 字节内（规范允许前导垃圾），所以在这里读一段而不是
    只看开头五个字节。
    """
    extension = file_extension(uploaded_file.name)
    if extension != PDF:
        raise ValidationError("PDF 类型仅支持：pdf。")
    if uploaded_file.size and uploaded_file.size > PDF_MAX_BYTES:
        limit_mb = PDF_MAX_BYTES // (1024 * 1024)
        raise ValidationError(f"PDF 文件不能超过 {limit_mb} MB。")

    content_type = _declared_content_type(uploaded_file)
    if content_type and content_type.split(";", 1)[0].strip().lower() != "application/pdf":
        raise ValidationError("文件 MIME 类型与所选媒体类型不匹配。")

    reset_file_position(uploaded_file)
    header = uploaded_file.read(1024)
    reset_file_position(uploaded_file)
    if not re.search(rb"%PDF-\d+\.\d+", header):
        raise ValidationError("上传文件不是有效的 PDF 文档。")


def _validate_video_signature(uploaded_file, extension):
    reset_file_position(uploaded_file)
    header = uploaded_file.read(64)
    reset_file_position(uploaded_file)
    if extension == "mp4" and b"ftyp" not in header:
        raise ValidationError("上传文件不是有效的 MP4 视频。")
    if extension == "webm" and not header.startswith(b"\x1a\x45\xdf\xa3"):
        raise ValidationError("上传文件不是有效的 WebM 视频。")


def validate_media_file(uploaded_file, kind):
    """Validate extension, size, MIME family and basic binary signature.

    图片那一半（扩展名、大小、MIME、真实图片签名）与头像、个人图册逐条相同，
    住在 :func:`core.uploads.validate_image_upload`；视频是这里独有的口径，
    仍留在此处。
    """
    if not uploaded_file:
        raise ValidationError("请选择要上传的文件。")
    if kind == IMAGE:
        return validate_image_upload(
            uploaded_file,
            label="图片",
            max_bytes=IMAGE_MAX_BYTES,
        )
    if kind == PDF:
        return _validate_pdf(uploaded_file)
    if kind != VIDEO:
        raise ValidationError("媒体类型无效。")

    extension = file_extension(uploaded_file.name)
    if extension not in VIDEO_EXTENSIONS:
        allowed = ", ".join(sorted(VIDEO_EXTENSIONS))
        raise ValidationError(f"{VIDEO} 类型仅支持：{allowed}。")
    if uploaded_file.size and uploaded_file.size > VIDEO_MAX_BYTES:
        limit_mb = VIDEO_MAX_BYTES // (1024 * 1024)
        raise ValidationError(f"{VIDEO} 文件不能超过 {limit_mb} MB。")

    content_type = _declared_content_type(uploaded_file)
    if content_type and not content_type.startswith("video/"):
        raise ValidationError("文件 MIME 类型与所选媒体类型不匹配。")

    _validate_video_signature(uploaded_file, extension)

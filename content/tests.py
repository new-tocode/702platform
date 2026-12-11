"""Acceptance tests for public club content and media rendering."""

import contextlib
import importlib
from io import BytesIO, StringIO
from pathlib import Path
import re
import shutil
import tempfile
import time

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, RequestFactory, TestCase, override_settings
from django.utils import timezone, translation
from django.utils.functional import Promise
from django.urls import reverse
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from core.models import AuditLog
from media.models import MediaFile

from . import tier_rules
from .forms import AwardForm, PaperForm, PatentForm
from .models import (
    AcademicPaper,
    Award,
    ContentPage,
    ContentSettings,
    HomeSlide,
    Patent,
    Showcase,
)
from .selectors import _choice_value
from .services import DuplicatePaper, create_paper
from .views import MARKDOWN_PREVIEW_MAX_CHARS
from .similarity import find_similar_award, normalize
from .validators import IMAGE_LIMIT, MAX_IMAGE_MB


User = get_user_model()
TEST_MEDIA_ROOT = Path(tempfile.mkdtemp(prefix="competition-club-content-"))


def image_upload(name="showcase.png"):
    stream = BytesIO()
    Image.new("RGB", (4, 4), color="#119955").save(stream, format="PNG")
    return SimpleUploadedFile(name, stream.getvalue(), content_type="image/png")


def video_upload(name="club.mp4"):
    return SimpleUploadedFile(
        name,
        b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00" + b"video-data",
        content_type="video/mp4",
    )


def pdf_upload(name="club-charter.pdf"):
    return SimpleUploadedFile(
        name,
        b"%PDF-1.4\n%%EOF\n",
        content_type="application/pdf",
    )


@override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
class PublicContentAcceptanceTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEST_MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.admin = User.objects.create_superuser(
            username="content-admin",
            password="Admin-Password-123!",
        )
        self.member = User.objects.create_user(
            username="showcase-member",
            password="Member-Password-123!",
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.member.profile.full_name = "展示成员"
        self.member.profile.save(update_fields=["full_name"])
        self.image = MediaFile.objects.create(
            file=image_upload(),
            kind=MediaFile.IMAGE,
            caption="成员照片",
            uploader=self.admin,
        )

    def test_about_shortcut_and_generic_page_route_render_the_same_page(self):
        page = ContentPage.objects.create(
            slug="about",
            title="通用简介页",
            content="简介正文。",
            is_published=True,
        )

        shortcut_response = self.client.get(reverse("content:about"))
        generic_response = self.client.get(
            reverse("content:page_detail", args=(page.slug,))
        )

        self.assertEqual(shortcut_response.status_code, 200)
        self.assertEqual(generic_response.status_code, 200)
        self.assertContains(shortcut_response, page.title)
        self.assertContains(generic_response, page.title)
        self.assertEqual(shortcut_response.context["page"].pk, page.pk)
        self.assertEqual(generic_response.context["page"].pk, page.pk)

    def test_arbitrary_published_page_slug_is_public(self):
        page = ContentPage.objects.create(
            slug="rules",
            title="社团规章",
            content="这里是社团规章。",
            is_published=True,
        )

        response = self.client.get(
            reverse("content:page_detail", args=(page.slug,))
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, page.title)
        self.assertContains(response, page.content)

    def test_unpublished_arbitrary_page_is_not_public(self):
        page = ContentPage.objects.create(
            slug="contact",
            title="联系方式",
            content="不应公开的联系方式。",
            is_published=False,
        )

        response = self.client.get(
            reverse("content:page_detail", args=(page.slug,))
        )

        self.assertEqual(response.status_code, 404)

    def test_missing_page_slug_returns_not_found(self):
        response = self.client.get(
            reverse("content:page_detail", args=("does-not-exist",))
        )

        self.assertEqual(response.status_code, 404)

    def test_page_index_lists_published_pages_except_about(self):
        about = ContentPage.objects.create(
            slug="about",
            title="关于我们",
            content="简介正文。",
            is_published=True,
        )
        rules = ContentPage.objects.create(
            slug="rules",
            title="社团规章",
            content="规章正文。",
            is_published=True,
        )
        draft = ContentPage.objects.create(
            slug="draft",
            title="未发布页面",
            content="草稿正文。",
            is_published=False,
        )

        response = self.client.get(reverse("content:page_index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, rules.title)
        self.assertContains(
            response, reverse("content:page_detail", args=(rules.slug,))
        )
        # 社团简介已有 /about/ 固定入口，不在清单里重复出现。
        self.assertNotContains(response, about.title)
        self.assertNotContains(
            response, reverse("content:page_detail", args=("about",))
        )
        self.assertNotContains(response, draft.title)

    def test_page_index_shows_empty_state_without_extra_pages(self):
        response = self.client.get(reverse("content:page_index"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "暂时没有更多公开页面")

    def test_home_links_to_page_index(self):
        response = self.client.get(reverse("accounts:home"))

        self.assertContains(response, "更多页面")
        self.assertContains(response, reverse("content:page_index"))

    def test_home_shows_active_home_slides_in_order(self):
        second = HomeSlide.objects.create(
            image=self.image, title="第二张", sort_order=2, is_active=True
        )
        first = HomeSlide.objects.create(
            image=self.image, title="第一张", sort_order=1, is_active=True
        )
        HomeSlide.objects.create(
            image=self.image, title="已停用图", sort_order=0, is_active=False
        )

        response = self.client.get(reverse("accounts:home"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.image.file.url)
        self.assertContains(response, first.title)
        self.assertContains(response, second.title)
        self.assertNotContains(response, "已停用图")
        self.assertLess(body.index(first.title), body.index(second.title))

    def test_home_reel_renders_one_frame_per_active_slide(self):
        HomeSlide.objects.create(
            image=self.image, title="甲图", sort_order=1, is_active=True
        )
        HomeSlide.objects.create(
            image=self.image, title="乙图", sort_order=2, is_active=True
        )
        HomeSlide.objects.create(
            image=self.image, title="丙图", sort_order=3, is_active=False
        )

        body = self.client.get(reverse("accounts:home")).content.decode()

        # 同一块空间内每张图各一帧，默认选中第一帧，未启用的不渲染。
        self.assertEqual(body.count('class="reel-radio"'), 2)
        self.assertEqual(body.count("checked"), 1)
        self.assertEqual(body.count('class="reel-plane"'), 2)

    def test_home_has_no_reel_without_slides(self):
        response = self.client.get(reverse("accounts:home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "reel-plane")

    def test_home_slide_rejects_video_media(self):
        video = MediaFile.objects.create(
            file=video_upload(),
            kind=MediaFile.VIDEO,
            caption="轮播视频",
            uploader=self.admin,
        )
        slide = HomeSlide(image=video, title="视频幻灯片")

        with self.assertRaises(ValidationError):
            slide.full_clean()

    def test_top_nav_marks_more_pages_section(self):
        ContentPage.objects.create(
            slug="rules",
            title="社团规章",
            content="规章正文。",
            is_published=True,
        )
        more_pages_link = '<a href="/pages/" aria-current="page">更多页面</a>'

        index_response = self.client.get(reverse("content:page_index"))
        detail_response = self.client.get(
            reverse("content:page_detail", args=("rules",))
        )

        self.assertContains(index_response, more_pages_link, html=True)
        self.assertContains(detail_response, more_pages_link, html=True)
        # 附加页面不再借用「社团简介」的栏目高亮。
        self.assertNotContains(
            detail_response, '<a href="/about/" aria-current="page"'
        )

    def test_published_about_page_is_public_and_renders_media(self):
        page = ContentPage.objects.create(
            slug="about",
            title="关于社团",
            content="这是社团简介。",
            is_published=True,
        )
        page.attachments.add(self.image)

        response = self.client.get(reverse("content:about"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, page.title)
        self.assertContains(response, page.content)
        self.assertContains(response, self.image.file.url)
        self.assertContains(response, "成员照片")

    def test_missing_about_page_shows_empty_state_instead_of_404(self):
        """/about/ 是顶栏固定入口，内容尚未录入时不应报 404。"""

        response = self.client.get(reverse("content:about"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "社团简介")
        self.assertContains(response, "尚未发布")

    def test_unpublished_about_page_shows_empty_state_without_leaking_draft(self):
        ContentPage.objects.create(
            slug="about",
            title="未发布简介",
            content="不应公开。",
            is_published=False,
        )

        response = self.client.get(reverse("content:about"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "尚未发布")
        # 草稿的标题与正文都不能泄漏到响应里。
        self.assertNotContains(response, "未发布简介")
        self.assertNotContains(response, "不应公开。")

    def test_markdown_is_rendered_and_unsafe_html_is_removed(self):
        ContentPage.objects.create(
            slug="about",
            title="Markdown 简介",
            content="**安全文本**<script>alert('xss')</script>",
            is_published=True,
        )

        response = self.client.get(reverse("content:about"))

        self.assertContains(response, "<strong>安全文本</strong>", html=True)
        self.assertNotContains(response, "<script>")
        self.assertNotContains(response, "alert('xss')")

    def test_video_media_is_rendered_on_public_page(self):
        video = MediaFile.objects.create(
            file=video_upload(),
            kind=MediaFile.VIDEO,
            caption="社团活动视频",
            uploader=self.admin,
        )
        page = ContentPage.objects.create(
            slug="about",
            title="视频简介",
            content="包含视频。",
            is_published=True,
        )
        page.attachments.add(video)

        response = self.client.get(reverse("content:about"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<video", html=False)
        self.assertContains(response, video.file.url)

    def test_pdf_attachment_renders_preview_and_new_tab_link(self):
        document = MediaFile.objects.create(
            file=pdf_upload(),
            kind=MediaFile.PDF,
            caption="社团章程",
            uploader=self.admin,
        )
        page = ContentPage.objects.create(
            slug="about",
            title="章程简介",
            content="章程见附件。",
            is_published=True,
        )
        page.attachments.add(document)

        response = self.client.get(reverse("content:about"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<iframe", html=False)
        self.assertContains(response, f"{document.file.url}#view=FitH")
        self.assertContains(
            response,
            f'<a href="{document.file.url}" target="_blank" rel="noopener">',
            html=False,
        )
        self.assertContains(response, "在新标签页打开")

    def test_awards_are_public_and_sorted_by_year(self):
        older = Award.objects.create(
            title="旧奖项",
            competition="旧赛事",
            year=2024,
            level="校级",
            winners="甲队",
        )
        newer = Award.objects.create(
            title="新奖项",
            competition="新赛事",
            year=2025,
            level="省级",
            winners="乙队",
        )
        newer.certificates.add(self.image)

        response = self.client.get(reverse("content:awards"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn(older.title, body)
        self.assertIn(newer.title, body)
        self.assertLess(body.index(newer.title), body.index(older.title))
        self.assertIn(self.image.file.url, body)

    def test_award_shows_advisor_and_splits_certificates_from_photos(self):
        """证书与参赛图各成一组，且图下不再出现说明小字。"""
        award = Award.objects.create(
            title="数学建模一等奖",
            competition="全国大学生数学建模竞赛",
            year=2025,
            level="国家级",
            winners="张三",
            advisor="李老师、王老师",
        )
        certificate = MediaFile.objects.create(
            file=image_upload("certificate.png"),
            kind=MediaFile.IMAGE,
            caption="证书扫描件的说明",
            uploader=self.admin,
        )
        photo = MediaFile.objects.create(
            file=image_upload("scene.png"),
            kind=MediaFile.IMAGE,
            caption="现场照片的说明",
            uploader=self.admin,
        )
        award.certificates.add(certificate)
        award.photos.add(photo)

        response = self.client.get(reverse("content:awards"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "李老师、王老师")
        # 两个分组标题各出现一次，两组图都在，且证书排在参赛图片之前。
        self.assertEqual(body.count("获奖证书"), 1)
        self.assertEqual(body.count("参赛图片"), 1)
        self.assertLess(body.index("获奖证书"), body.index("参赛图片"))
        self.assertEqual(body.count(certificate.file.url), 1)
        self.assertEqual(body.count(photo.file.url), 1)
        self.assertLess(body.index(certificate.file.url), body.index(photo.file.url))
        # 说明小字去掉，但仍留在 alt 里给读屏软件。
        self.assertNotIn("证书扫描件的说明<", body)
        self.assertNotIn("现场照片的说明<", body)
        self.assertIn('alt="证书扫描件的说明"', body)
        # 别处（社团简介）的说明小字不受影响。
        page = ContentPage.objects.create(
            slug="about",
            title="简介",
            content="正文",
            is_published=True,
        )
        page.attachments.add(certificate)
        about_body = self.client.get(reverse("content:about")).content.decode()
        self.assertIn("<figcaption>证书扫描件的说明</figcaption>", about_body)

    def test_award_shows_its_tier_and_the_certificate_wording(self):
        """层级挂在标题旁，证书上的写法照原样展示——「东北赛区一等奖」是省级那一档。"""
        Award.objects.create(
            title="物联网设计一等奖",
            competition="全国大学生物联网设计竞赛",
            year=2025,
            tier=tier_rules.PROVINCIAL,
            level="东北赛区一等奖",
            winners="张三",
        )

        body = self.client.get(reverse("content:awards")).content.decode()

        self.assertIn("省级", body)
        self.assertIn("东北赛区一等奖", body)

    def test_award_without_advisor_or_media_renders(self):
        # 级别与获奖人现在必填，这里空着是照着「改必填之前录进来的老记录」写：
        # 模板对它们的判断因此不能拆。
        Award.objects.create(
            title="只有基本信息的奖项",
            competition="某赛事",
            year=2023,
        )

        response = self.client.get(reverse("content:awards"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn("只有基本信息的奖项", body)
        self.assertNotIn("<dt>指导老师</dt>", body)
        self.assertNotIn("<h3 class=\"award-subtitle\">获奖证书</h3>", body)

    def test_only_active_showcase_entries_are_public(self):
        active = Showcase.objects.create(
            member=self.member,
            intro="积极参加竞赛。",
            sort_order=1,
            is_active=True,
            photo=self.image,
        )
        Showcase.objects.create(
            member=self.member,
            intro="不应展示。",
            sort_order=0,
            is_active=False,
            photo=self.image,
        )

        response = self.client.get(reverse("content:showcase"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, active.intro)
        self.assertContains(response, "展示成员")
        self.assertNotContains(response, "不应展示。")
        self.assertContains(response, self.image.file.url)

    def test_admin_can_manage_content_but_member_cannot(self):
        self.client.force_login(self.admin)
        admin_response = self.client.get("/admin/content/contentpage/")
        self.assertEqual(admin_response.status_code, 200)

        self.client.force_login(self.member)
        member_response = self.client.get("/admin/content/contentpage/")
        self.assertEqual(member_response.status_code, 302)

    def test_admin_can_create_published_about_page_with_attachment(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("admin:content_contentpage_add"),
            {
                "slug": "about",
                "title": "管理员简介",
                "content": "管理员发布的简介。",
                "is_published": "on",
                "attachments": [self.image.pk],
                "_save": "保存",
            },
        )

        self.assertEqual(response.status_code, 302)
        page = ContentPage.objects.get(slug="about")
        self.assertTrue(page.is_published)
        self.assertEqual(list(page.attachments.all()), [self.image])

    def test_admin_can_upload_valid_image_media(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("admin:media_mediafile_add"),
            {
                "file": image_upload("admin-upload.png"),
                "kind": MediaFile.IMAGE,
                "caption": "Admin 图片",
                "_save": "保存",
            },
        )

        self.assertEqual(response.status_code, 302)
        uploaded = MediaFile.objects.get(caption="Admin 图片")
        self.assertEqual(uploaded.uploader, self.admin)
        self.assertEqual(uploaded.kind, MediaFile.IMAGE)


class AwardSearchAndPagingTests(TestCase):
    """一条关键字搜全部字段，条目多了按每页条数分页。

    这一组只读页面、不落文件，所以不需要 MEDIA_ROOT 那套夹具。
    """

    def setUp(self):
        self.awards = [
            Award.objects.create(
                title="数学建模一等奖",
                competition="全国大学生数学建模竞赛",
                year=2024,
                tier=tier_rules.NATIONAL,
                level="国家级",
                winners="张三、李四",
                advisor="王老师",
            ),
            Award.objects.create(
                title="程序设计银奖",
                competition="ICPC 区域赛",
                year=2023,
                tier=tier_rules.PROVINCIAL,
                level="省级",
                winners="Alice",
                advisor="陈老师",
            ),
        ]

    def search(self, keyword, **params):
        return self.client.get(reverse("content:awards"), {"q": keyword, **params})

    def test_keyword_matches_each_field(self):
        cases = {
            "张三": "数学建模一等奖",  # 姓名
            "陈老师": "程序设计银奖",  # 指导老师
            "建模竞赛": "数学建模一等奖",  # 赛事
            "程序设计": "程序设计银奖",  # 奖项名称
            "省级": "程序设计银奖",  # 级别
            "2024": "数学建模一等奖",  # 年份
            "24": "数学建模一等奖",  # 年份按前缀也能命中
        }
        for keyword, expected in cases.items():
            with self.subTest(keyword=keyword):
                response = self.search(keyword)
                body = response.content.decode()
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected, body)
                for award in self.awards:
                    if award.title != expected:
                        self.assertNotIn(award.title, body)

    def test_searching_a_tier_word_finds_records_by_their_tier(self):
        """证书上写「东北赛区一等奖」的记录，搜「省级」也要找得到。"""
        Award.objects.create(
            title="物联网设计一等奖",
            competition="全国大学生物联网设计竞赛",
            year=2025,
            tier=tier_rules.PROVINCIAL,
            level="东北赛区一等奖",
            winners="张三",
        )

        body = self.search("省级").content.decode()

        self.assertIn("物联网设计一等奖", body)
        # 另一条是国家级，不该被「省级」带出来。
        self.assertNotIn("数学建模一等奖", body)

    def test_searching_a_competition_name_does_not_pull_in_every_tier(self):
        """「全国大学生数学建模竞赛」里有「全国」，但搜索不该变成「所有国家级」。

        层级词只认整词命中（见 `selectors.TIER_KEYWORDS`）：按包含匹配的话，
        搜一个赛事名就会把整个层级的人都叫出来。
        """
        body = self.search("全国大学生数学建模竞赛").content.decode()

        self.assertIn("数学建模一等奖", body)
        self.assertNotIn("程序设计银奖", body)

    def test_search_keeps_keyword_in_box_and_offers_clearing(self):
        body = self.search("张三").content.decode()

        self.assertIn('value="张三"', body)
        self.assertIn(reverse("content:awards"), body)

    def test_no_match_says_so_instead_of_the_empty_state(self):
        body = self.search("查无此人").content.decode()

        self.assertIn("查无此人", body)
        self.assertNotIn("暂时没有获奖记录。", body)

    def test_page_size_is_limited_to_the_offered_options(self):
        for index in range(25):
            Award.objects.create(
                title=f"填充奖项 {index}",
                competition="填充赛事",
                year=2020,
            )

        def shown(**params):
            body = self.client.get(reverse("content:awards"), params).content.decode()
            return body.count('class="panel reveal"')

        self.assertEqual(shown(), 10, "默认每页 10 条")
        self.assertEqual(shown(per_page="20"), 20)
        self.assertEqual(shown(per_page="40"), 27)
        # 白名单外的值一律回落到默认，而不是照单全收。
        self.assertEqual(shown(per_page="1000"), 10)
        self.assertEqual(shown(per_page="abc"), 10)

    def test_pagination_links_preserve_search_and_page_size(self):
        for index in range(25):
            Award.objects.create(
                title=f"建模填充 {index}",
                competition="全国大学生数学建模竞赛",
                year=2020,
            )

        body = self.client.get(
            reverse("content:awards"), {"q": "建模", "per_page": "10"}
        ).content.decode()

        self.assertIn("第 1 / 3 页", body)
        self.assertIn("q=%E5%BB%BA%E6%A8%A1", body)  # 页码链接带着关键字
        self.assertIn("per_page=10", body)

        second = self.client.get(
            reverse("content:awards"), {"q": "建模", "per_page": "10", "page": "2"}
        ).content.decode()
        self.assertIn("第 2 / 3 页", second)

    def test_pagination_hidden_when_everything_fits_on_one_page(self):
        body = self.client.get(reverse("content:awards")).content.decode()

        self.assertIn("共 2 项记录", body)
        self.assertNotIn("第 1 / 1 页", body)

    def test_per_page_control_appears_only_when_paging_can_matter(self):
        self.assertNotIn("每页", self.client.get(reverse("content:awards")).content.decode())

        for index in range(11):
            Award.objects.create(
                title=f"填充奖项 {index}", competition="填充赛事", year=2020
            )
        body = self.client.get(reverse("content:awards")).content.decode()

        self.assertIn("每页", body)
        self.assertIn("per_page=40", body)


class CertificateArchiveTests(TestCase):
    """勾选若干条记录，把它们的获奖证书打成一个 zip 下载。"""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEST_MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.member = User.objects.create_user(
            username="archive-member", password="Member-Password-123!"
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.url = reverse("content:award_certificates")

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def media(self, name, kind=MediaFile.IMAGE, caption=""):
        return MediaFile.objects.create(
            file=image_upload(name) if kind == MediaFile.IMAGE else video_upload(name),
            kind=kind,
            caption=caption,
            uploader=self.member,
        )

    def award(self, title, year=2024, **media):
        award = Award.objects.create(
            title=title, competition="赛事", year=year, level="国家级"
        )
        for field, items in media.items():
            getattr(award, field).add(*items)
        return award

    def archive_of(self, response):
        """把响应体读成一个 zip。FileResponse 是流式的，没有 .content。"""
        import zipfile

        return zipfile.ZipFile(BytesIO(b"".join(response.streaming_content)))

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_member_downloads_selected_certificates_only(self):
        first = self.award(
            "数学建模一等奖",
            certificates=[self.media("a.png")],
            photos=[self.media("scene.png")],
        )
        second = self.award("程序设计银奖", year=2023, certificates=[self.media("b.png")])
        self.award("没传证书的奖", year=2022)
        self.client.force_login(self.member)

        response = self.client.post(self.url, {"award": [first.pk, second.pk]})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        bundle = self.archive_of(response)
        self.assertEqual(len(bundle.namelist()), 2)
        self.assertEqual(
            sorted(bundle.namelist()),
            ["2023-程序设计银奖.png", "2024-数学建模一等奖.png"],
        )
        # 参赛图片不进包：这是「下载获奖证书」这句话的字面意思。
        self.assertNotIn("scene", "".join(bundle.namelist()))

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_download_name_is_the_attachment_name_and_is_utf8(self):
        award = self.award("建模", certificates=[self.media("a.png")])
        self.client.force_login(self.member)

        response = self.client.post(self.url, {"award": [award.pk]})

        disposition = response["Content-Disposition"]
        self.assertIn("attachment", disposition)
        self.assertIn("filename*=utf-8''", disposition.lower())
        self.assertIn("%E8%8E%B7%E5%A5%96%E8%AF%81%E4%B9%A6", disposition)  # 获奖证书

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_duplicate_names_get_a_serial(self):
        award = self.award(
            "同名证书", certificates=[self.media("same.png"), self.media("same.png")]
        )
        self.client.force_login(self.member)

        bundle = self.archive_of(self.client.post(self.url, {"award": [award.pk]}))

        self.assertEqual(
            sorted(bundle.namelist()), ["2024-同名证书-1.png", "2024-同名证书-2.png"]
        )

    def test_guests_are_sent_to_login(self):
        response = self.client.post(self.url, {"award": ["1"]})

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_get_is_not_allowed(self):
        self.client.force_login(self.member)

        self.assertEqual(self.client.get(self.url).status_code, 405)

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_nothing_selected_returns_to_the_list_with_a_message(self):
        award = self.award("有证书", certificates=[self.media("a.png")])
        self.client.force_login(self.member)

        response = self.client.post(
            self.url, {"award": [], "next": f"/awards/?q=x"}, follow=True
        )

        self.assertRedirects(response, "/awards/?q=x")
        self.assertIn("请先勾选要下载的获奖记录。", [str(m) for m in response.context["messages"]])

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_selection_without_certificates_is_refused(self):
        award = self.award("只有现场图", photos=[self.media("scene.png")])
        self.client.force_login(self.member)

        response = self.client.post(self.url, {"award": [award.pk]}, follow=True)

        self.assertRedirects(response, reverse("content:awards"))
        self.assertIn(
            "所选的记录里还没有上传获奖证书。",
            [str(m) for m in response.context["messages"]],
        )

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_bogus_ids_are_ignored_rather_than_crashing(self):
        award = self.award("有证书", certificates=[self.media("a.png")])
        self.client.force_login(self.member)

        response = self.client.post(self.url, {"award": ["abc", str(award.pk), "-1"]})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.archive_of(response).namelist()), 1)

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_missing_files_are_skipped_not_fatal(self):
        kept = self.media("kept.png")
        gone = self.media("gone.png")
        award = self.award("两张证书", certificates=[kept, gone])
        Path(gone.file.path).unlink()
        self.client.force_login(self.member)

        response = self.client.post(self.url, {"award": [award.pk]}, follow=True)

        bundle = self.archive_of(response)
        # 缺的那张跳过，剩下这张照常进包；序号只落在真正装进去的文件上，
        # 所以剩一张时名字里没有序号。
        self.assertEqual(bundle.namelist(), ["2024-两张证书.png"])

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_too_many_records_at_once_is_refused(self):
        awards = [
            self.award(f"奖项 {index}", year=2000 + index, certificates=[self.media(f"{index}.png")])
            for index in range(3)
        ]
        self.client.force_login(self.member)

        with override_settings():
            from . import views

            original = views.MAX_ARCHIVE_AWARDS
            views.MAX_ARCHIVE_AWARDS = 2
            try:
                response = self.client.post(
                    self.url, {"award": [award.pk for award in awards]}, follow=True
                )
            finally:
                views.MAX_ARCHIVE_AWARDS = original

        self.assertIn(
            "一次最多打包 2 条记录，请分批下载。",
            [str(m) for m in response.context["messages"]],
        )

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_only_members_see_the_checkboxes(self):
        award = self.award("有证书", certificates=[self.media("a.png")])

        guest = self.client.get(reverse("content:awards")).content.decode()
        self.assertNotIn("data-award-pick", guest)
        self.assertNotIn("下载所选证书", guest)

        self.client.force_login(self.member)
        member = self.client.get(reverse("content:awards")).content.decode()
        self.assertContains(self.client.get(reverse("content:awards")), "下载所选证书")
        self.assertIn(f'value="{award.pk}"', member)
        self.assertIn("已选 1 条", member)
        self.assertIn("全选本页", member)

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_records_without_certificates_have_no_checkbox(self):
        with_certificate = self.award("有证书", certificates=[self.media("a.png")])
        without = self.award("没证书", year=2019)
        self.client.force_login(self.member)

        body = self.client.get(reverse("content:awards")).content.decode()

        self.assertIn(f'value="{with_certificate.pk}"', body)
        self.assertNotIn(f'value="{without.pk}"', body)


class TierRulesTests(TestCase):
    """层级措辞的折叠与推断：证书上的写法千变万化，层级只有那几档。

    这是判重「同一层级」那一半的文字基础，也是迁移回填历史记录用的规则——两处共用
    同一个模块（见 content/tier_rules.py），所以在这里逐条钉住。
    """

    def fold(self, text):
        return tier_rules.fold_tier_terms(tier_rules.normalize(text))

    def test_provincial_spellings_fold_to_the_same_token(self):
        wanted = self.fold("省一等奖")
        for wording in (
            "省级一等奖",
            "省赛一等奖",
            "东北赛区一等奖",
            "黑龙江赛区一等奖",
            "华北赛区一等奖",
            "区域赛一等奖",
        ):
            with self.subTest(wording=wording):
                self.assertEqual(self.fold(wording), wanted)

    def test_the_rank_survives_the_fold(self):
        # 折的是层级，不是名次：一等奖与二等奖仍分得开。
        self.assertNotEqual(self.fold("省一等奖"), self.fold("省二等奖"))

    def test_the_competition_name_is_not_eaten_by_the_fold(self):
        """「全国…竞赛东北赛区」折完仍带着「竞赛」——地名之外的词一个字不动。

        竞赛名与赛区写法写在同一个字段里时，两条记录要靠「归一化后完全相同」才拦得
        住；折叠把「竞赛」卷进去，两边就折不成同一个串了。
        """
        self.assertEqual(
            self.fold("全国大学生物联网设计竞赛东北赛区一等奖"),
            self.fold("全国大学生物联网设计竞赛省一等奖"),
        )

    def test_derive_reads_the_wording_next_to_the_rank(self):
        cases = {
            "省一等奖": tier_rules.PROVINCIAL,
            "东北赛区一等奖": tier_rules.PROVINCIAL,
            "黑龙江赛区一等奖": tier_rules.PROVINCIAL,
            "国家级一等奖": tier_rules.NATIONAL,
            "全国一等奖": tier_rules.NATIONAL,
            "国家级": tier_rules.NATIONAL,
            "省级": tier_rules.PROVINCIAL,
            "校级选拔赛一等奖": tier_rules.SCHOOL,
            # 开头的「全国」是赛事名的一部分，说明层级的是紧挨名次的「东北赛区」。
            "全国大学生物联网设计竞赛东北赛区一等奖": tier_rules.PROVINCIAL,
            "全国大学生数学建模竞赛一等奖": tier_rules.NATIONAL,
            # 认不出：奖名里没有层级词。
            "数学建模一等奖": "",
            "": "",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(tier_rules.derive_tier(text), expected)

    def test_derive_falls_back_to_the_next_text(self):
        """level 认不出时看 title；level 说了话就不看 title。"""
        self.assertEqual(
            tier_rules.derive_tier("", "全国大学生数学建模竞赛一等奖"),
            tier_rules.NATIONAL,
        )
        self.assertEqual(
            tier_rules.derive_tier("省级", "全国大学生数学建模竞赛一等奖"),
            tier_rules.PROVINCIAL,
        )


class AwardTierBackfillTests(TestCase):
    """迁移 0006 的回填：认得出的写进去，认不出的留空并打印出来。

    这条迁移只在部署时跑一次、跑完就不容易重来，所以连执行路径一起钉住（分类规则
    本身由 `TierRulesTests` 逐条钉）。
    """

    def backfill(self):
        module = importlib.import_module("content.migrations.0006_award_tier")
        output = StringIO()
        with contextlib.redirect_stdout(output):
            module.backfill_tiers(apps, None)
        return output.getvalue()

    def test_it_writes_the_tier_it_can_read(self):
        national = Award.objects.create(
            title="数学建模一等奖",
            competition="全国大学生数学建模竞赛",
            year=2024,
            level="国家级",
            winners="张三",
        )
        provincial = Award.objects.create(
            title="物联网设计一等奖",
            competition="全国大学生物联网设计竞赛",
            year=2025,
            level="东北赛区一等奖",
            winners="李四",
        )
        unknown = Award.objects.create(
            title="某奖",
            competition="某赛事",
            year=2023,
            level="一等奖",
            winners="王五",
        )

        body = self.backfill()

        national.refresh_from_db()
        provincial.refresh_from_db()
        unknown.refresh_from_db()
        self.assertEqual(national.tier, tier_rules.NATIONAL)
        self.assertEqual(provincial.tier, tier_rules.PROVINCIAL)
        # 认不出的留空：判重对它「不比这一项」，等人工在后台补。
        self.assertEqual(unknown.tier, "")
        self.assertIn("认不出层级 1 条", body)
        self.assertIn(f"#{unknown.pk}", body)


class AwardSimilarityTests(TestCase):
    """判重：同年份、同赛事、同批获奖人、同层级才算同一条。

    身份里没有奖项名称与级别写法——「省一等奖」与「东北赛区一等奖」是同一层，
    措辞的差别不该让它们变成两条（这正是过去漏判的那一类）。
    """

    def setUp(self):
        self.existing = Award.objects.create(
            title="数学建模一等奖",
            competition="全国大学生数学建模竞赛",
            year=2024,
            tier=tier_rules.NATIONAL,
            level="国家级",
            winners="张三、李四",
            advisor="王建华",
        )

    def find(self, **overrides):
        values = {
            "competition": "全国大学生数学建模竞赛",
            "tier": tier_rules.NATIONAL,
            "year": 2024,
            "winners": "张三、李四",
        }
        values.update(overrides)
        return find_similar_award(**values)

    def test_normalize_folds_width_case_space_and_punctuation(self):
        self.assertEqual(normalize("  数学建模 ＡＢＣ 一等奖  "), "数学建模abc一等奖")
        self.assertEqual(normalize("张三，李四"), normalize("张三, 李四"))
        self.assertEqual(normalize("Zhang-San"), "zhangsan")
        self.assertEqual(normalize(None), "")

    def test_exact_duplicate_is_found(self):
        self.assertEqual(self.find(), self.existing)

    def test_differences_of_width_space_and_punctuation_still_count_as_the_same(self):
        # 同一个人把同一条又填了一遍，只是输入法不同。
        self.assertEqual(
            self.find(
                competition="全国大学生数学建模竞赛 ",
                winners="张三, 李四",
            ),
            self.existing,
        )

    def test_one_wrong_character_is_still_the_same_record(self):
        # 「竞赛」打成「竟赛」：归一化看不出来，靠相似度这一关。
        self.assertEqual(self.find(competition="全国大学生数学建模竟赛"), self.existing)

    def test_a_different_tier_is_a_different_record(self):
        """省级与国家级各录一条，正是页面要的「每个奖最多两级」。"""
        self.assertIsNone(self.find(tier=tier_rules.PROVINCIAL))

    def test_the_provincial_spelling_does_not_make_a_second_record(self):
        """报上来的那一例：整串写进赛事名，换个赛区写法仍是同一条。

        pg_trgm 对这两个串只有 0.61（换一种写法还会更低），指望相似度是靠不住的；
        折叠之后它们是同一个串，第一关就拦住了。
        """
        Award.objects.create(
            title="物联网设计一等奖",
            competition="全国大学生物联网设计竞赛省一等奖",
            year=2025,
            tier=tier_rules.PROVINCIAL,
            level="省一等奖",
            winners="张三、李四",
        )

        found = self.find(
            competition="全国大学生物联网设计竞赛东北赛区一等奖",
            tier=tier_rules.PROVINCIAL,
            year=2025,
        )

        self.assertIsNotNone(found)
        self.assertEqual(found.competition, "全国大学生物联网设计竞赛省一等奖")

    def test_a_different_team_is_a_different_record(self):
        self.assertIsNone(self.find(winners="王五、赵六"))

    def test_one_more_teammate_is_a_different_record(self):
        # 「张三」与「张三、李四」是两批人：同名同姓的另一个人也在队里，
        # 合成一条会把两个人并成一个。
        self.assertIsNone(self.find(winners="张三"))

    def test_another_year_is_a_different_record(self):
        self.assertIsNone(self.find(year=2023))

    def test_another_competition_is_a_different_record(self):
        self.assertIsNone(self.find(competition="中国机器人大赛"))

    def test_a_legacy_row_with_blank_fields_is_still_compared(self):
        """层级与获奖人改必填之前录进来的记录，这里空的也算数。

        （新记录填不出空值——表单不放行，见 `MemberAwardCreateTests`。）
        """
        award = Award.objects.create(
            title="老记录的奖项",
            competition="某赛事",
            year=2020,
        )

        self.assertEqual(self.find(competition="某赛事", year=2020, winners=""), award)

    def test_a_legacy_row_without_a_tier_does_not_veto(self):
        """认不出层级的老记录留的是空值：「没填」不等于「另一个层级」。

        它不否决谁——不确定不该变成一次莫名的拒绝。它也就拦不住谁，所以迁移把
        认不出的记录打印出来，请人工在后台补。
        """
        legacy = Award.objects.create(
            title="老记录的奖项",
            competition="某赛事",
            year=2020,
            winners="甲队",
        )

        self.assertEqual(
            self.find(
                competition="某赛事", tier=tier_rules.PROVINCIAL, year=2020, winners="甲队"
            ),
            legacy,
        )

    def test_leaving_a_field_blank_does_not_slip_past(self):
        """填了获奖人的那条在前，重复提交时留空——仍是同一条。

        「没填」不等于「不一样」：按不一样处理的话，重复的人只要把这一项空着就能
        绕过去。赛事与获奖人现在必填，前台填不出空值，但判重不能只靠表单那一关
        兜着（脚本写入、历史数据都到得了这里）。
        """
        self.assertEqual(self.find(winners=""), self.existing)
        self.assertEqual(self.find(competition=""), self.existing)
        # 两边都空着就没什么可比的了：只剩年份与层级，那不构成「同一条」的证据。
        self.assertIsNone(self.find(competition="", winners=""))

    def test_record_can_be_excluded_from_its_own_check(self):
        self.assertIsNone(self.find(exclude_pk=self.existing.pk))

    def test_missing_year_has_nothing_to_compare_against(self):
        self.assertIsNone(self.find(year=None))

    def test_check_stays_bounded_with_hundreds_of_records(self):
        """几百条记录下判重不能退化成整表逐条比。"""
        bulk = [
            Award(
                title=f"填充奖项 {index}",
                competition="填充赛事",
                year=2010 + index % 10,
                level="校级",
                winners=f"填充成员{index}",
            )
            for index in range(600)
        ]
        Award.objects.bulk_create(bulk)
        self.assertEqual(Award.objects.count(), 601)

        # 一字之差的那条：第一关（逐条比字符串）过不了，才轮到第二关算相似度，
        # 两条查询各一次——不会因为记录变多就按条数长出查询。
        with self.assertNumQueries(2):
            started = time.perf_counter()
            found = self.find(competition="全国大学生数学建模竟赛")
            elapsed = time.perf_counter() - started

        self.assertEqual(found, self.existing)
        # 上限给得很松——正常在十几毫秒；这条线是防「整表逐条比」的退化，
        # 不是性能指标。
        self.assertLess(elapsed, 0.5)


class DuplicateAwardReportTests(TestCase):
    """疑似重复清单只管报、不管改：留哪条要人判断（留谁的证书、谁的描述）。"""

    def report(self):
        out = StringIO()
        call_command("report_duplicate_awards", stdout=out)
        return out.getvalue()

    def award(self, **overrides):
        values = {
            "title": "物联网设计一等奖",
            "competition": "全国大学生物联网设计竞赛",
            "year": 2025,
            "tier": tier_rules.PROVINCIAL,
            "level": "省一等奖",
            "winners": "张三、李四",
        }
        values.update(overrides)
        return Award.objects.create(**values)

    def test_records_differing_only_in_wording_are_reported(self):
        older = self.award(competition="全国大学生物联网设计竞赛省一等奖")
        newer = self.award(
            competition="全国大学生物联网设计竞赛东北赛区一等奖",
            level="东北赛区一等奖",
        )

        body = self.report()

        self.assertIn(f"#{older.pk}", body)
        self.assertIn(f"#{newer.pk}", body)
        self.assertIn("省级", body)
        self.assertIn("1 组疑似重复", body)

    def test_the_region_wording_inside_the_competition_does_not_split_a_group(self):
        """赛事名里写没写赛区，不该影响「这是不是同一场比赛」。"""
        self.award(competition="全国大学生物联网设计竞赛")
        self.award(competition="全国大学生物联网设计竞赛东北赛区")

        self.assertIn("1 组疑似重复", self.report())

    def test_a_legacy_row_without_a_tier_is_grouped_too(self):
        # 当年漏判留下的那两条，多半就是空层级的那批。
        self.award(tier="", level="")
        self.award(tier="", level="", title="物联网设计二等奖")

        body = self.report()

        self.assertIn("层级未填", body)
        self.assertIn("2 条记录", body)

    def test_other_tiers_teams_or_years_are_not_grouped(self):
        self.award()
        self.award(tier=tier_rules.NATIONAL, level="国家级一等奖")
        self.award(winners="王五、赵六")
        self.award(year=2024)

        self.assertIn("没有发现疑似重复", self.report())

    def test_the_report_changes_nothing(self):
        self.award()
        self.award(level="东北赛区一等奖")
        before = list(Award.objects.values_list("pk", "title", "level", "tier"))

        self.report()

        self.assertEqual(
            list(Award.objects.values_list("pk", "title", "level", "tier")), before
        )


class MemberAwardCreateTests(TestCase):
    """登录成员在前台添加获奖记录：上传、判重、审计、门槛。"""

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEST_MEDIA_ROOT, ignore_errors=True)

    def setUp(self):
        self.member = User.objects.create_user(
            username="award-author", password="Member-Password-123!"
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.url = reverse("content:award_create")

    def payload(self, **overrides):
        values = {
            "title": "数学建模一等奖",
            "competition": "全国大学生数学建模竞赛",
            "year": "2024",
            "tier": tier_rules.NATIONAL,
            "level": "国家级",
            "winners": "张三、李四",
            "advisor": "王建华",
        }
        values.update(overrides)
        return values

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_member_adds_a_record_with_images(self):
        self.client.force_login(self.member)

        response = self.client.post(
            self.url,
            {
                **self.payload(),
                "certificates": [image_upload("cert.png")],
                "photos": [image_upload("scene.png")],
            },
            follow=True,
        )

        award = Award.objects.get(title="数学建模一等奖")
        self.assertRedirects(
            response, f"{reverse('content:awards')}?q=%E6%95%B0%E5%AD%A6%E5%BB%BA%E6%A8%A1%E4%B8%80%E7%AD%89%E5%A5%96"
        )
        self.assertEqual(award.advisor, "王建华")
        self.assertEqual([m.kind for m in award.certificates.all()], [MediaFile.IMAGE])
        self.assertEqual([m.kind for m in award.photos.all()], [MediaFile.IMAGE])
        self.assertEqual(award.certificates.first().uploader, self.member)
        self.assertIn("获奖记录已添加。", [str(m) for m in response.context["messages"]])

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_images_land_in_the_shared_media_library(self):
        self.client.force_login(self.member)

        self.client.post(
            self.url,
            {**self.payload(), "certificates": [image_upload("cert.png")]},
        )

        uploaded = MediaFile.objects.get()
        self.assertEqual(uploaded.uploader, self.member)
        self.assertTrue(uploaded.file.name.startswith("uploads/"))

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_creation_is_audited(self):
        self.client.force_login(self.member)

        self.client.post(self.url, self.payload())

        entry = AuditLog.objects.get(action="content.award.create")
        self.assertEqual(entry.user, self.member)
        self.assertEqual(entry.target_id, str(Award.objects.get().pk))

    def test_duplicate_record_is_refused_and_the_existing_one_is_named(self):
        Award.objects.create(**{**self.payload(), "year": 2024})
        self.client.force_login(self.member)

        response = self.client.post(self.url, self.payload())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Award.objects.count(), 1)
        errors = response.context["form"].non_field_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("数学建模一等奖", errors[0])
        self.assertIn("张三、李四", errors[0])
        # 判重不看奖名了：拦下的是哪一档，得在话里说明白。
        self.assertIn("国家级", errors[0])

    def test_duplicate_through_a_typo_is_refused_too(self):
        Award.objects.create(**{**self.payload(), "year": 2024})
        self.client.force_login(self.member)

        response = self.client.post(
            self.url, self.payload(competition="全国大学生数学建模竟赛")
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Award.objects.count(), 1)

    def test_a_second_record_in_the_same_tier_is_refused_whatever_it_is_called(self):
        """同一层级下只留一条：奖名与级别写法不同，也还是同一条。

        一个队在同一年的同一场比赛里只会拿到一个名次；确实是另一条的（换个赛道
        之类），走后台那条放行的路。
        """
        Award.objects.create(**{**self.payload(), "year": 2024})
        self.client.force_login(self.member)

        response = self.client.post(
            self.url,
            self.payload(
                title="数学建模二等奖",
                competition="全国大学生数学建模竞赛（复赛）",
                level="国家级二等奖",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Award.objects.count(), 1)
        self.assertEqual(len(response.context["form"].non_field_errors()), 1)

    def test_the_same_provincial_award_under_another_wording_is_refused(self):
        """报上来的那一例：先录「东北赛区一等奖」，再录「省一等奖」——同一条。"""
        Award.objects.create(
            **{
                **self.payload(),
                "title": "物联网设计一等奖",
                "competition": "全国大学生物联网设计竞赛",
                "tier": tier_rules.PROVINCIAL,
                "level": "东北赛区一等奖",
                "year": 2025,
            }
        )
        self.client.force_login(self.member)

        response = self.client.post(
            self.url,
            self.payload(
                title="物联网设计一等奖",
                competition="全国大学生物联网设计竞赛",
                tier=tier_rules.PROVINCIAL,
                level="省一等奖",
                year="2025",
            ),
        )

        self.assertEqual(Award.objects.count(), 1)
        errors = response.context["form"].non_field_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("省级", errors[0])

    def test_the_other_tier_may_record_the_same_award(self):
        """省级与国家级各一条——「每个奖最多两级」说的就是这个。

        两条记录唯一的差别就是层级：判重不能只看奖名与级别写法。
        """
        Award.objects.create(**{**self.payload(), "year": 2024})
        self.client.force_login(self.member)

        self.client.post(
            self.url, self.payload(tier=tier_rules.PROVINCIAL), follow=True
        )

        self.assertEqual(Award.objects.count(), 2)

    def test_a_different_team_may_record_the_same_award(self):
        Award.objects.create(**{**self.payload(), "year": 2024})
        self.client.force_login(self.member)

        response = self.client.post(
            self.url, self.payload(winners="王五、赵六"), follow=True
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Award.objects.count(), 2)

    def test_same_award_in_another_year_is_not_a_duplicate(self):
        Award.objects.create(**{**self.payload(), "year": 2023})
        self.client.force_login(self.member)

        self.client.post(self.url, self.payload(year="2024"))

        self.assertEqual(Award.objects.count(), 2)

    def test_guests_cannot_open_or_post_the_form(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.client.post(self.url, self.payload()).status_code, 302)
        self.assertEqual(Award.objects.count(), 0)

    def test_members_see_the_entry_button_on_the_list(self):
        guest = self.client.get(reverse("content:awards")).content.decode()
        self.assertNotIn(reverse("content:award_create"), guest)

        self.client.force_login(self.member)
        member = self.client.get(reverse("content:awards")).content.decode()
        self.assertIn(reverse("content:award_create"), member)

    def test_year_out_of_range_is_refused(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, self.payload(year="20244"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("year", response.context["form"].errors)
        self.assertEqual(Award.objects.count(), 0)

    def test_the_six_text_fields_are_all_required(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, {})

        errors = response.context["form"].errors
        for field in ("title", "competition", "year", "tier", "level", "winners"):
            self.assertIn(field, errors)
        self.assertEqual(Award.objects.count(), 0)

    def test_model_also_requires_tier_level_and_winners(self):
        """表单之外（脚本写入、后台）也拦得住：``blank=False`` 在模型上。"""
        award = Award(title="奖项", competition="赛事", year=2024)

        with self.assertRaises(ValidationError) as caught:
            award.full_clean()

        self.assertIn("tier", caught.exception.message_dict)
        self.assertIn("level", caught.exception.message_dict)
        self.assertIn("winners", caught.exception.message_dict)

    def test_the_chosen_tier_is_stored(self):
        self.client.force_login(self.member)

        self.client.post(self.url, self.payload(tier=tier_rules.PROVINCIAL))

        self.assertEqual(Award.objects.get().tier, tier_rules.PROVINCIAL)

    def test_advisor_may_stay_empty(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, {**self.payload(), "advisor": ""}, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Award.objects.get().advisor, "")

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_too_many_images_in_one_category_is_refused(self):
        self.client.force_login(self.member)

        response = self.client.post(
            self.url,
            {
                **self.payload(),
                "certificates": [
                    image_upload(f"cert-{index}.png") for index in range(IMAGE_LIMIT + 1)
                ],
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("certificates", response.context["form"].errors)
        self.assertEqual(Award.objects.count(), 0)

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_a_non_image_upload_is_refused(self):
        self.client.force_login(self.member)

        response = self.client.post(
            self.url,
            {**self.payload(), "certificates": [video_upload("clip.mp4")]},
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("certificates", response.context["form"].errors)
        self.assertEqual(Award.objects.count(), 0)

    @override_settings(MEDIA_ROOT=TEST_MEDIA_ROOT)
    def test_form_asks_for_a_year_by_default(self):
        self.client.force_login(self.member)

        body = self.client.get(self.url).content.decode()

        self.assertIn(f'value="{timezone.localdate().year}"', body)


class AwardFormTranslationTests(TestCase):
    """英文界面上不该出现中文——这一条看的是**声明**，不是渲染结果。

    CI 不编译 ``.mo``（见 .github/workflows/ci.yml：测试只解析 .po 源文件），所以
    渲染出来一律是中文，拿渲染结果断言在 CI 上必然假红。改成看声明本身：

    * **标签**：ModelForm 默认拿模型的 ``verbose_name`` 当标签，而那些中文是写给后台
      的、不进 .po——不点名 ``Meta.labels`` 就会在英文表单上原样冒出来。惰性译文是
      个 ``Promise`` 代理，模型 ``verbose_name`` 是普通字符串，两者分得开。
    * **提示语**：``_("…{limit}…") % {...}`` 会在**导入那一刻**求值定型（那会儿语言
      还是中文），定型的结果就是个普通字符串；``format_lazy`` 才是代理。
    """

    def test_every_label_is_a_lazy_translation(self):
        form = AwardForm()

        plain = [
            name
            for name, field in form.fields.items()
            if not isinstance(field.label, Promise)
        ]

        self.assertEqual(
            plain, [], f"这些字段的标签不是惰性译文（多半是从模型 verbose_name 漏过来的）：{plain}"
        )

    def test_tier_choices_are_lazy_translations(self):
        """层级下拉的选项标签也要可译——模型上那份 choices 必须用惰性译文。"""
        # 空选项（Django 的「---------」）不算，其余三个都必须是惰性译文。
        choices = [
            (value, label)
            for value, label in AwardForm().fields["tier"].choices
            if value
        ]

        self.assertEqual(len(choices), 3)
        for value, label in choices:
            with self.subTest(value=value):
                self.assertIsInstance(label, Promise)

    def test_help_texts_are_formatted_lazily(self):
        form = AwardForm()

        for name in ("certificates", "photos"):
            field = form.fields[name]
            with self.subTest(field=name):
                self.assertIsInstance(field.help_text, Promise)
                # 数字确实填进去了（不是留着占位符，也不是写死的旧上限）。
                self.assertIn(str(IMAGE_LIMIT), str(field.help_text))
                self.assertIn(str(MAX_IMAGE_MB), str(field.help_text))

    def test_model_labels_are_not_reused_on_the_front_end(self):
        """模型上的 verbose_name 仍然只给后台用，没被顺手改成惰性。"""
        model_labels = {field.verbose_name for field in Award._meta.fields}

        self.assertIn("获奖人/团队", model_labels)
        self.assertNotIn("获奖人 / 团队", model_labels)


def paper_payload(**overrides):
    values = {
        "title": "图神经网络综述",
        "authors": "张三、李四",
        "venue": "计算机学报",
        "year": "2024",
        "paper_type": "journal",
        "indexing": "core",
        "doi": "10.1234/gnn-survey",
        "note": "2024 年第 3 期，页码 45-52。",
        "abstract": "一篇**综述**。",
    }
    values.update(overrides)
    return values


def patent_payload(**overrides):
    values = {
        "title": "一种边缘计算任务调度方法",
        "inventors": "张三、李四",
        "patent_number": "CN202410123456.7",
        "year": "2024",
        "patent_type": "invention",
        "status": "granted",
        "summary": "面向**边缘节点**的任务调度方法。",
    }
    values.update(overrides)
    return values


class AchievementHubTests(TestCase):
    """社团成果聚合页：三类成果各一张卡，进入后才是清单。"""

    def setUp(self):
        Award.objects.create(
            title="数学建模一等奖",
            competition="全国大学生数学建模竞赛",
            year=2024,
            tier=tier_rules.NATIONAL,
            level="国家级",
            winners="张三",
        )
        AcademicPaper.objects.create(
            title="图神经网络综述",
            authors="张三",
            venue="计算机学报",
            year=2025,
            paper_type="journal",
            indexing="core",
        )
        Patent.objects.create(
            title="一种边缘计算任务调度方法",
            inventors="李四",
            patent_number="CN202310000001.0",
            year=2023,
            patent_type="invention",
            status="granted",
        )

    def test_hub_is_public_and_links_to_three_sections(self):
        response = self.client.get(reverse("content:achievements"))

        self.assertEqual(response.status_code, 200)
        for label in ("社团成果", "历年获奖", "学术论文", "发明专利"):
            with self.subTest(label=label):
                self.assertContains(response, label)
        for name in ("content:awards", "content:papers", "content:patents"):
            with self.subTest(name=name):
                self.assertContains(response, reverse(name))
        summary = response.context["summary"]
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["awards"]["total"], 1)

    def test_hub_shows_empty_state_for_each_section(self):
        Award.objects.all().delete()
        AcademicPaper.objects.all().delete()
        Patent.objects.all().delete()

        response = self.client.get(reverse("content:achievements"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["summary"]["total"], 0)
        self.assertEqual(response.content.decode().count("暂无记录"), 3)

    def test_year_zero_is_not_treated_as_missing(self):
        Award.objects.all().delete()
        Award.objects.create(
            title="年份为零的旧记录",
            competition="旧赛事",
            year=0,
            tier=tier_rules.SCHOOL,
            level="校级",
            winners="张三",
        )

        response = self.client.get(reverse("content:achievements"))

        self.assertEqual(response.context["summary"]["awards"]["latest"], 0)
        self.assertContains(response, "最近 0")

    def test_top_nav_marks_achievements_on_hub_and_each_section(self):
        active = (
            f'<a href="{reverse("content:achievements")}" aria-current="page">社团成果</a>'
        )

        for name in (
            "content:achievements",
            "content:awards",
            "content:papers",
            "content:patents",
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.context["nav_section"], "achievements")
                self.assertContains(response, active, html=True)

    def test_home_links_to_the_hub(self):
        response = self.client.get(reverse("accounts:home"))

        self.assertContains(response, "社团成果")
        self.assertContains(response, reverse("content:achievements"))

    def test_top_nav_stays_on_achievements_for_the_create_forms(self):
        member = User.objects.create_user(
            username="achievement-author", password="Member-Password-123!"
        )
        member.must_change_password = False
        member.save(update_fields=["must_change_password"])
        self.client.force_login(member)

        for name in (
            "content:award_create",
            "content:paper_create",
            "content:patent_create",
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(name))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["nav_section"], "achievements")

    def test_admin_can_open_paper_and_patent_admin(self):
        admin = User.objects.create_superuser(
            username="achievement-admin", password="Admin-Password-123!"
        )
        self.client.force_login(admin)

        for path in ("/admin/content/academicpaper/", "/admin/content/patent/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_admin_paper_save_is_audited(self):
        admin = User.objects.create_superuser(
            username="achievement-admin-audit", password="Admin-Password-123!"
        )
        self.client.force_login(admin)

        response = self.client.post(
            "/admin/content/academicpaper/add/",
            {
                "title": "后台添加的论文",
                "authors": "后台作者",
                "venue": "后台期刊",
                "year": "2024",
                "paper_type": "journal",
                "indexing": "",
                "doi": "",
                "abstract": "",
            },
        )

        self.assertEqual(response.status_code, 302)
        paper = AcademicPaper.objects.get(title="后台添加的论文")
        audit = AuditLog.objects.get(
            action="content.paper.create", target_id=str(paper.pk)
        )
        self.assertEqual(audit.user, admin)


class PaperPublicListTests(TestCase):
    """学术论文清单：公开、按年份倒序、一个框搜全部。"""

    def setUp(self):
        self.newer = AcademicPaper.objects.create(
            title="图神经网络综述",
            authors="张三、李四",
            venue="计算机学报",
            year=2024,
            paper_type="journal",
            indexing="core",
            doi="10.1234/gnn-survey",
            note="2024 年第 3 期，页码 45-52。",
            abstract="一篇**综述**。",
        )
        self.older = AcademicPaper.objects.create(
            title="边缘计算调度",
            authors="王五",
            venue="ICPC 2023",
            year=2023,
            paper_type="conference",
            indexing="none",
        )

    def test_papers_are_public_and_sorted_by_year(self):
        response = self.client.get(reverse("content:papers"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.newer.title, body)
        self.assertIn(self.older.title, body)
        self.assertLess(body.index(self.newer.title), body.index(self.older.title))
        self.assertIn("中文核心", body)
        self.assertIn("会议论文", body)
        self.assertIn("https://doi.org/10.1234/gnn-survey", body)
        self.assertIn("2024 年第 3 期，页码 45-52。", body)
        self.assertIn("<strong>综述</strong>", body)

    def test_keyword_matches_each_field(self):
        cases = {
            "张三": "图神经网络综述",
            "计算机学报": "图神经网络综述",
            "会议论文": "边缘计算调度",
            "中文核心": "图神经网络综述",
            "未收录": "边缘计算调度",
            "2023": "边缘计算调度",
            "24": "图神经网络综述",
            "gnn-survey": "图神经网络综述",  # DOI
            "页码 45-52": "图神经网络综述",  # 说明
            "综述": "图神经网络综述",  # 摘要
        }
        for keyword, expected in cases.items():
            with self.subTest(keyword=keyword):
                body = self.client.get(
                    reverse("content:papers"), {"q": keyword}
                ).content.decode()
                self.assertIn(expected, body)
                other = (
                    self.older.title
                    if expected == self.newer.title
                    else self.newer.title
                )
                self.assertNotIn(other, body)

    def test_no_match_says_so_instead_of_the_empty_state(self):
        body = self.client.get(
            reverse("content:papers"), {"q": "查无此论文"}
        ).content.decode()

        self.assertIn("没有匹配「查无此论文」的论文。", body)
        self.assertNotIn("暂时没有论文记录。", body)

    def test_empty_state_without_records(self):
        AcademicPaper.objects.all().delete()

        body = self.client.get(reverse("content:papers")).content.decode()

        self.assertIn("暂时没有论文记录。", body)

    def test_abstract_is_rendered_as_sanitized_markdown(self):
        self.newer.abstract = "**安全**<script>alert('xss')</script>"
        self.newer.save(update_fields=["abstract"])

        body = self.client.get(reverse("content:papers")).content.decode()

        self.assertIn("<strong>安全</strong>", body)
        self.assertNotIn("<script>", body)
        self.assertNotIn("alert('xss')", body)

    def test_pagination_links_preserve_search_and_page_size(self):
        for index in range(24):
            AcademicPaper.objects.create(
                title=f"填充论文 {index}",
                authors="填充作者",
                venue="填充期刊",
                year=2020,
                paper_type="journal",
            )

        body = self.client.get(
            reverse("content:papers"), {"q": "填充", "per_page": "10"}
        ).content.decode()

        self.assertIn("第 1 / 3 页", body)
        self.assertIn("q=%E5%A1%AB%E5%85%85", body)
        self.assertIn("per_page=10", body)


class PatentPublicListTests(TestCase):
    """发明专利清单：公开、按年份倒序、状态与类型都能搜。"""

    def setUp(self):
        self.granted = Patent.objects.create(
            title="一种边缘计算任务调度方法",
            inventors="张三、李四",
            patent_number="CN202410123456.7",
            year=2024,
            patent_type="invention",
            status="granted",
            summary="面向**边缘节点**的任务调度方法。",
        )
        self.pending = Patent.objects.create(
            title="一种可折叠支架",
            inventors="王五",
            patent_number="CN202320000002.1",
            year=2023,
            patent_type="utility",
            status="reviewing",
        )

    def test_patents_are_public_and_sorted_by_year(self):
        response = self.client.get(reverse("content:patents"))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.granted.title, body)
        self.assertIn(self.pending.title, body)
        self.assertLess(body.index(self.granted.title), body.index(self.pending.title))
        self.assertIn("发明专利", body)
        self.assertIn("实用新型", body)
        self.assertIn("已授权", body)
        self.assertIn("审查中", body)
        self.assertIn("CN202410123456.7", body)
        self.assertIn("<strong>边缘节点</strong>", body)

    def test_keyword_matches_each_field(self):
        cases = {
            "张三": "一种边缘计算任务调度方法",
            "CN202320000002.1": "一种可折叠支架",
            "实用新型": "一种可折叠支架",
            "已授权": "一种边缘计算任务调度方法",
            "审查中": "一种可折叠支架",
            "2023": "一种可折叠支架",
            "边缘节点": "一种边缘计算任务调度方法",  # 简介
        }
        for keyword, expected in cases.items():
            with self.subTest(keyword=keyword):
                body = self.client.get(
                    reverse("content:patents"), {"q": keyword}
                ).content.decode()
                self.assertIn(expected, body)
                other = (
                    self.pending.title
                    if expected == self.granted.title
                    else self.granted.title
                )
                self.assertNotIn(other, body)

    def test_empty_state_without_records(self):
        Patent.objects.all().delete()

        body = self.client.get(reverse("content:patents")).content.decode()

        self.assertIn("暂时没有专利记录。", body)

    def test_no_match_says_so_instead_of_the_empty_state(self):
        body = self.client.get(
            reverse("content:patents"), {"q": "查无此专利"}
        ).content.decode()

        self.assertIn("没有匹配「查无此专利」的专利。", body)
        self.assertNotIn("暂时没有专利记录。", body)

    def test_pagination_links_preserve_search_and_page_size(self):
        for index in range(24):
            Patent.objects.create(
                title=f"填充专利 {index}",
                inventors="填充发明人",
                patent_number=f"CN2024000{index:04d}.0",
                year=2020,
                patent_type="invention",
                status="granted",
            )

        body = self.client.get(
            reverse("content:patents"), {"q": "填充", "per_page": "10"}
        ).content.decode()

        self.assertIn("第 1 / 3 页", body)
        self.assertIn("q=%E5%A1%AB%E5%85%85", body)
        self.assertIn("per_page=10", body)


class PaperContributionTests(TestCase):
    """成员在前台登记论文；访客只能看。"""

    def setUp(self):
        self.member = User.objects.create_user(
            username="paper-member", password="Member-Password-123!"
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.url = reverse("content:paper_create")

    def test_guest_is_redirected_from_form_and_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.client.post(self.url, paper_payload()).status_code, 302)
        self.assertEqual(AcademicPaper.objects.count(), 0)

    def test_member_adds_a_paper(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, paper_payload(), follow=True)

        paper = AcademicPaper.objects.get()
        self.assertEqual(paper.title, "图神经网络综述")
        self.assertEqual(paper.authors, "张三、李四")
        self.assertEqual(paper.paper_type, "journal")
        self.assertEqual(paper.indexing, "core")
        self.assertEqual(paper.note, "2024 年第 3 期，页码 45-52。")
        self.assertEqual(
            response.redirect_chain,
            [(f"{reverse('content:papers')}?q=%E5%9B%BE%E7%A5%9E%E7%BB%8F%E7%BD%91%E7%BB%9C%E7%BB%BC%E8%BF%B0", 302)],
        )
        self.assertIn("论文记录已添加。", [str(m) for m in response.context["messages"]])
        audit = AuditLog.objects.get(action="content.paper.create")
        self.assertEqual(audit.user, self.member)
        self.assertEqual(audit.target_id, str(paper.pk))

    def test_duplicate_title_and_authors_are_refused(self):
        AcademicPaper.objects.create(
            title="Graph Neural Networks: A Survey",
            authors="Zhang San, Li Si",
            venue="Journal",
            year=2024,
            paper_type="journal",
        )
        self.client.force_login(self.member)

        response = self.client.post(
            self.url,
            paper_payload(
                title="graph neural networks a survey",
                authors="Zhang San, Li Si",
            ),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(AcademicPaper.objects.count(), 1)
        errors = response.context["form"].non_field_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("已经登记过同一篇论文", errors[0])

    def test_service_refuses_a_duplicate_even_when_the_form_check_is_bypassed(self):
        """表单的即时提示之外，服务层在咨询锁里还要再查一次。"""
        kwargs = {
            "title": "图神经网络综述",
            "authors": "张三、李四",
            "venue": "计算机学报",
            "year": 2024,
            "paper_type": "journal",
            "indexing": "core",
            "doi": "",
            "abstract": "",
        }
        create_paper(**kwargs, user=self.member)

        with self.assertRaises(DuplicatePaper):
            create_paper(**kwargs, user=self.member)

        self.assertEqual(AcademicPaper.objects.count(), 1)

    def test_different_year_is_not_a_duplicate(self):
        AcademicPaper.objects.create(
            title="图神经网络综述",
            authors="张三、李四",
            venue="计算机学报",
            year=2023,
            paper_type="journal",
        )
        self.client.force_login(self.member)

        self.client.post(self.url, paper_payload(year="2024"), follow=True)

        self.assertEqual(AcademicPaper.objects.count(), 2)

    def test_year_out_of_range_is_refused(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, paper_payload(year="20244"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("year", response.context["form"].errors)
        self.assertEqual(AcademicPaper.objects.count(), 0)

    def test_required_fields_are_all_enforced(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, {})

        for field in ("title", "authors", "venue", "year", "paper_type"):
            self.assertIn(field, response.context["form"].errors)
        self.assertEqual(AcademicPaper.objects.count(), 0)

    def test_members_see_the_add_button_but_guests_do_not(self):
        guest = self.client.get(reverse("content:papers")).content.decode()
        self.assertNotIn(reverse("content:paper_create"), guest)

        self.client.force_login(self.member)
        member = self.client.get(reverse("content:papers")).content.decode()
        self.assertIn(reverse("content:paper_create"), member)


class PaperNoteHintTests(TestCase):
    """说明输入框的浅色提示：默认值随界面语言，后台填过就以后台为准。"""

    def setUp(self):
        self.member = User.objects.create_user(
            username="paper-hint-member", password="Member-Password-123!"
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.client.force_login(self.member)
        self.url = reverse("content:paper_create")

    def test_default_hint_is_shown_until_the_backend_sets_one(self):
        body = self.client.get(self.url).content.decode()

        self.assertIn('class="hint-input"', body)
        self.assertIn('placeholder="见刊年卷期页码、发表日期、录用日期等"', body)

    def test_backend_hint_overrides_the_default(self):
        ContentSettings.objects.create(paper_note_hint="自定义：卷期页码与日期")

        body = self.client.get(self.url).content.decode()

        self.assertIn('placeholder="自定义：卷期页码与日期"', body)
        self.assertNotIn("见刊年卷期页码", body)

    def test_blank_backend_hint_falls_back_to_the_default(self):
        ContentSettings.objects.create(paper_note_hint="   ")

        body = self.client.get(self.url).content.decode()

        self.assertIn("见刊年卷期页码、发表日期、录用日期等", body)

    def test_default_hint_is_a_lazy_translation(self):
        """默认提示必须是惰性译文；渲染出来的英文不在 CI 上断言。

        ``.mo`` 不进版本库、CI 也不编译（见 ``.github/workflows/ci.yml``），
        请求 ``/en/`` 拿到的仍是中文；拿渲染结果断言英文在 CI 上必然假红。
        译文本身由 ``core.tests.InterfaceTranslationAcceptanceTests`` 解析
        ``.po`` 兜底。
        """
        from django.utils.functional import Promise

        with translation.override("en"):
            placeholder = ContentSettings.paper_note_placeholder()

        self.assertIsInstance(placeholder, Promise)

    def test_backend_admin_allows_only_one_settings_row(self):
        from django.contrib import admin

        model_admin = admin.site._registry[ContentSettings]
        request = RequestFactory().get("/admin/")
        request.user = User.objects.create_superuser(
            username="hint-admin", password="Admin-Password-123!"
        )

        self.assertTrue(model_admin.has_add_permission(request))
        ContentSettings.objects.create(paper_note_hint="已配置")
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))


class PatentContributionTests(TestCase):
    """成员在前台登记专利；专利号是身份，重复的拦下。"""

    def setUp(self):
        self.member = User.objects.create_user(
            username="patent-member", password="Member-Password-123!"
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.url = reverse("content:patent_create")

    def test_guest_is_redirected_from_form_and_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.assertEqual(self.client.post(self.url, patent_payload()).status_code, 302)
        self.assertEqual(Patent.objects.count(), 0)

    def test_member_adds_a_patent(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, patent_payload(), follow=True)

        patent = Patent.objects.get()
        self.assertEqual(patent.title, "一种边缘计算任务调度方法")
        self.assertEqual(patent.patent_number, "CN202410123456.7")
        self.assertEqual(patent.patent_type, "invention")
        self.assertEqual(patent.status, "granted")
        self.assertEqual(response.status_code, 200)
        self.assertIn("专利记录已添加。", [str(m) for m in response.context["messages"]])
        audit = AuditLog.objects.get(action="content.patent.create")
        self.assertEqual(audit.user, self.member)
        self.assertEqual(audit.target_id, str(patent.pk))

    def test_duplicate_patent_number_is_refused_ignoring_case_and_spaces(self):
        Patent.objects.create(**{**patent_payload(), "year": 2024})
        self.client.force_login(self.member)

        response = self.client.post(
            self.url,
            patent_payload(patent_number=" cn202410123456.7 "),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(Patent.objects.count(), 1)
        self.assertIn("patent_number", response.context["form"].errors)

    def test_database_rejects_duplicate_patent_numbers(self):
        Patent.objects.create(**{**patent_payload(), "year": 2024})

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Patent.objects.create(
                    **{**patent_payload(), "year": 2025, "patent_number": "cn202410123456.7"}
                )

    def test_model_clean_removes_whitespace_from_the_patent_number(self):
        patent = Patent(
            title="一种边缘计算任务调度方法",
            inventors="张三",
            patent_number="CN 2024 1 0123456.7",
            year=2024,
            patent_type="invention",
            status="granted",
        )

        patent.full_clean()

        self.assertEqual(patent.patent_number, "CN202410123456.7")

    def test_year_out_of_range_is_refused(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, patent_payload(year="20244"))

        self.assertEqual(response.status_code, 200)
        self.assertIn("year", response.context["form"].errors)
        self.assertEqual(Patent.objects.count(), 0)

    def test_required_fields_are_all_enforced(self):
        self.client.force_login(self.member)

        response = self.client.post(self.url, {})

        for field in ("title", "inventors", "patent_number", "year", "patent_type", "status"):
            self.assertIn(field, response.context["form"].errors)
        self.assertEqual(Patent.objects.count(), 0)

    def test_members_see_the_add_button_but_guests_do_not(self):
        guest = self.client.get(reverse("content:patents")).content.decode()
        self.assertNotIn(reverse("content:patent_create"), guest)

        self.client.force_login(self.member)
        member = self.client.get(reverse("content:patents")).content.decode()
        self.assertIn(reverse("content:patent_create"), member)


class AchievementFormTranslationTests(TestCase):
    """新增的两张成果表单也守同一条双语规矩：标签与选项都是惰性译文。"""

    def test_every_label_is_a_lazy_translation(self):
        for form_class in (PaperForm, PatentForm):
            form = form_class()
            plain = [
                name
                for name, field in form.fields.items()
                if not isinstance(field.label, Promise)
            ]
            with self.subTest(form=form_class.__name__):
                self.assertEqual(
                    plain,
                    [],
                    f"这些字段的标签不是惰性译文（多半是从模型 verbose_name 漏过来的）：{plain}",
                )

    def test_choice_labels_are_lazy_translations(self):
        cases = (
            (PaperForm(), "paper_type"),
            (PaperForm(), "indexing"),
            (PatentForm(), "patent_type"),
            (PatentForm(), "status"),
        )
        for form, field_name in cases:
            choices = [
                (value, label)
                for value, label in form.fields[field_name].choices
                if value
            ]
            with self.subTest(form=type(form).__name__, field=field_name):
                self.assertTrue(choices)
                for value, label in choices:
                    self.assertIsInstance(label, Promise)


class ChoiceValueTests(TestCase):
    """搜索关键词对到 choices 码值的逻辑。

    CI 不编译 ``.mo``，英文页面会回退中文，所以这里不断言英文渲染结果；只钉
    「存储码 / 标签 / 别名」三种写法都能对到码值。英文标签是否齐全由
    ``core.tests.test_interface_translation`` 检查 ``.po`` 兜底。
    """

    def test_storage_code_and_label_match_case_insensitively(self):
        choices = (
            ("journal", "Journal paper"),
            ("conference", "Conference paper"),
        )

        self.assertEqual(_choice_value(choices, "journal", {}), "journal")
        self.assertEqual(_choice_value(choices, "Journal paper", {}), "journal")
        self.assertEqual(_choice_value(choices, "conference PAPER", {}), "conference")
        self.assertIsNone(_choice_value(choices, "workshop", {}))

    def test_alias_matches_case_insensitively(self):
        choices = (("sci", "SCI / EI"),)
        aliases = {"SCI/EI": "sci"}

        self.assertEqual(_choice_value(choices, "sci/ei", aliases), "sci")
        self.assertEqual(_choice_value(choices, "SCI / EI", aliases), "sci")

    def test_empty_keyword_has_no_choice(self):
        self.assertIsNone(_choice_value((("journal", "Journal paper"),), "", {}))


class PaperExternalUrlTests(TestCase):
    """DOI 与原文地址都变成一个安全可点的链接。"""

    def paper(self, doi):
        return AcademicPaper(
            title="论文", authors="作者", venue="期刊", year=2024,
            paper_type="journal", doi=doi,
        )

    def test_doi_gets_the_resolver_prefix(self):
        self.assertEqual(
            self.paper("10.1234/abc").external_url,
            "https://doi.org/10.1234/abc",
        )
        self.assertEqual(
            self.paper("doi:10.1234/abc").external_url,
            "https://doi.org/10.1234/abc",
        )

    def test_http_link_is_kept(self):
        self.assertEqual(
            self.paper("https://example.com/paper.pdf").external_url,
            "https://example.com/paper.pdf",
        )

    def test_blank_value_has_no_link(self):
        self.assertEqual(self.paper("").external_url, "")
        self.assertEqual(self.paper("   ").external_url, "")

    def test_other_schemes_fall_back_to_the_doi_resolver(self):
        self.assertEqual(
            self.paper("javascript:alert(1)").external_url,
            "https://doi.org/javascript:alert(1)",
        )


class MarkdownPreviewTests(TestCase):
    """输入框旁的「预览」：门槛、拒绝形态与发布后共用同一个渲染器。"""

    def setUp(self):
        self.member = User.objects.create_user(
            username="markdown-preview-member",
            password="Member-Password-123!",
        )
        self.member.must_change_password = False
        self.member.save(update_fields=["must_change_password"])
        self.url = reverse("content:markdown_preview")

    def test_requires_login(self):
        response = self.client.post(self.url, {"text": "**粗体**"})
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response.url)

    def test_get_is_not_allowed(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_renders_markdown_and_removes_unsafe_html(self):
        self.client.force_login(self.member)
        response = self.client.post(
            self.url,
            {"text": "# 标题\n\n**粗体**\n\n<script>alert(1)</script>"},
        )
        self.assertEqual(response.status_code, 200)
        html = response.json()["html"]
        self.assertIn("<h1>标题</h1>", html)
        self.assertIn("<strong>粗体</strong>", html)
        self.assertNotIn("<script>", html)
        self.assertNotIn("alert", html)

    def test_empty_text_returns_empty_html(self):
        self.client.force_login(self.member)
        response = self.client.post(self.url, {"text": ""})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"html": ""})

    def test_rejects_text_over_the_limit(self):
        self.client.force_login(self.member)
        response = self.client.post(
            self.url, {"text": "x" * (MARKDOWN_PREVIEW_MAX_CHARS + 1)}
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "too_long"})

    def test_csrf_is_enforced(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        self.assertEqual(client.post(self.url, {"text": "**粗体**"}).status_code, 403)


class MarkdownPreviewWidgetTests(TestCase):
    """哪些字段带预览标记、按钮文案跟不跟语言走。"""

    def test_front_forms_mark_only_their_markdown_fields(self):
        for form_class, field_name in (
            (AwardForm, "winners"),
            (PaperForm, "abstract"),
            (PatentForm, "summary"),
        ):
            with self.subTest(form=form_class.__name__):
                form = form_class()
                self.assertIn(
                    'data-markdown-preview="1"', str(form[field_name])
                )
                self.assertNotIn(
                    "data-markdown-preview", str(form["title"])
                )

    def test_widget_renders_the_preview_copy_hooks(self):
        """只认属性，不认渲染后的英文。

        ``.mo`` 不进版本库、CI 也不编译（见 ``.github/workflows/ci.yml``），
        渲染出来一律是中文；拿渲染结果断言英文在 CI 上必然假红。译文本身由
        ``core.tests.InterfaceTranslationAcceptanceTests`` 解析 ``.po`` 兜底。
        """
        html = str(PaperForm()["abstract"])
        for attribute in (
            "data-preview-label",
            "data-preview-hide-label",
            "data-preview-empty",
            "data-preview-error",
        ):
            self.assertIn(attribute, html)

    def test_every_admin_markdown_field_opts_into_preview(self):
        from django.contrib import admin
        from django.contrib.auth.models import AnonymousUser

        from notices.admin import NoticeAdmin
        from notices.models import Notice

        from .admin import (
            AcademicPaperAdmin,
            AwardAdmin,
            ContentPageAdmin,
            PatentAdmin,
            ShowcaseAdmin,
        )

        request = RequestFactory().get("/admin/")
        request.user = AnonymousUser()
        cases = (
            (ContentPageAdmin, ContentPage, "content"),
            (AwardAdmin, Award, "winners"),
            (AcademicPaperAdmin, AcademicPaper, "abstract"),
            (PatentAdmin, Patent, "summary"),
            (ShowcaseAdmin, Showcase, "intro"),
            (NoticeAdmin, Notice, "content"),
        )
        for model_admin, model, field_name in cases:
            with self.subTest(admin=model_admin.__name__):
                form_class = model_admin(model, admin.site).get_form(request)
                self.assertIn(
                    'data-markdown-preview="1"', str(form_class()[field_name])
                )

        # 同一个后台表单里的普通短文本不该被一刀切换成预览框。
        paper_form = AcademicPaperAdmin(AcademicPaper, admin.site).get_form(request)
        self.assertNotIn(
            "data-markdown-preview", str(paper_form()["authors"])
        )

    def test_base_template_exposes_preview_url(self):
        response = self.client.get(reverse("accounts:home"))
        self.assertContains(response, 'name="markdown-preview-url"')
        self.assertContains(response, "js/markdown_preview.js")

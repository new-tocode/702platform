from config import admin as platform_admin  # noqa: F401
from django.conf import settings
from django.conf.urls.i18n import i18n_patterns
from django.contrib import admin
from django.urls import include, path, re_path
from django.views.static import serve


urlpatterns = [
    # 后台不进双语名单：地址固定 /admin/，本站自己写的后台定制文案不做翻译，
    # 界面语言仍由 Django 自带的后台翻译决定（中文用户看到的还是中文）。
    path("admin/", admin.site.urls),
]

# 前台页面全部双语：英文走 /en/ 前缀，中文沿用改造前的地址
# （prefix_default_language=False，所以 / 与 /notices/ 一个字节都没变）。
# 于是**地址本身就决定了语言**：/ 是中文，/en/ 是英文，与浏览器语言、
# cookie 都无关；页面里的 {% url %}／reverse() 按当前语言自动加或去掉前缀。
urlpatterns += i18n_patterns(
    path("", include(("accounts.urls", "accounts"), namespace="accounts")),
    path("notices/", include(("notices.urls", "notices"), namespace="notices")),
    path("", include(("content.urls", "content"), namespace="content")),
    path("member/projects/", include(("projects.urls", "projects"), namespace="projects")),
    path(
        "member/reviews/",
        include(("reviews.urls", "reviews"), namespace="reviews"),
    ),
    path(
        "member/defenses/",
        include(("defenses.urls", "defenses"), namespace="defenses"),
    ),
    path(
        "member/competitions/",
        include(("competitions.urls", "competitions"), namespace="competitions"),
    ),
    path("member/equipment/", include(("equipment.urls", "equipment"), namespace="equipment")),
    path("member/space/", include(("discussion.urls", "discussion"), namespace="discussion")),
    path(
        "member/borrows/",
        include(("equipment.borrow_urls", "equipment_borrows"), namespace="equipment_borrows"),
    ),
    path(
        "member/notices/",
        include(
            ("notices.member_urls", "member_notices"),
            namespace="member_notices",
        ),
    ),
    prefix_default_language=False,
)

def _serve_public_media(request, path):
    """开发环境送公开媒体文件，并允许同源页面用 iframe 预览 PDF。

    线上 ``/media/`` 由 Nginx 直出，不带 Django 的安全头；本地若沿用默认的
    ``X-Frame-Options: DENY`` 与 ``frame-ancestors 'none'``，PDF 会在 iframe 里
    被拦掉，与线上行为不一致。只豁免这一条路由的这两个头，别处不动。
    """
    response = serve(request, path, document_root=settings.MEDIA_ROOT)
    response["Content-Security-Policy"] = "frame-ancestors 'self'"
    response.xframe_options_exempt = True
    return response


if settings.DEBUG:
    # 开发环境由 Django 送出媒体文件。只挂 MEDIA_ROOT（公开的媒体库配图与附件）；
    # 受保护的上传件在 PRIVATE_MEDIA_ROOT，**刻意不挂**——它们只能经视图取，
    # 本地也照这个口径走，免得「开发能直接访问、线上不能」这种差异掩盖了问题。
    urlpatterns += [
        re_path(
            rf"^{settings.MEDIA_URL.lstrip('/')}(?P<path>.*)$",
            _serve_public_media,
        )
    ]

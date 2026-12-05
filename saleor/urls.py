from django.conf import settings
from django.conf.urls.static import static
from django.contrib.staticfiles.views import serve
from django.urls import re_path
from django.views.decorators.csrf import csrf_exempt

from .core.views import jwks, serve_media_view
from .graphql.api import backend, schema
from .graphql.views import GraphQLView
from .plugins.views import (
    handle_global_plugin_webhook,
    handle_plugin_per_channel_webhook,
    handle_plugin_webhook,
)
from .product.amazon_views import (
    amazon_extract_view,
    amazon_health_view,
    amazon_image_proxy_view,
)
from .shipping.daakly.webhook_views import daakly_webhook_view
from .thumbnail.views import handle_original_image, handle_thumbnail

urlpatterns = [
    re_path(
        r"^graphql/$",
        csrf_exempt(GraphQLView.as_view(backend=backend, schema=schema)),
        name="api",
    ),
    re_path(
        r"^api/amazon-extract/?$",
        amazon_extract_view,
        name="amazon-extract",
    ),
    re_path(
        r"^api/amazon-image-proxy/?$",
        amazon_image_proxy_view,
        name="amazon-image-proxy",
    ),
    re_path(
        r"^api/amazon-health/?$",
        amazon_health_view,
        name="amazon-health",
    ),
    re_path(
        r"^api/daakly/webhook/?$",
        daakly_webhook_view,
        name="daakly-webhook",
    ),
    re_path(
        r"^plugins/channel/(?P<channel_slug>[.0-9A-Za-z_\-]+)/"
        r"(?P<plugin_id>[.0-9A-Za-z_\-]+)/",
        handle_plugin_per_channel_webhook,
        name="plugins-per-channel",
    ),
    re_path(
        r"^plugins/global/(?P<plugin_id>[.0-9A-Za-z_\-]+)/",
        handle_global_plugin_webhook,
        name="plugins-global",
    ),
    re_path(
        r"^plugins/(?P<plugin_id>[.0-9A-Za-z_\-]+)/",
        handle_plugin_webhook,
        name="plugins",
    ),
    re_path(
        (
            r"^thumbnail/(?P<instance_id>[.0-9A-Za-z_=\-]+)/(?P<size>\d+)/"
            r"(?:(?P<format>[a-zA-Z]+)/)?"
        ),
        handle_thumbnail,
        name="thumbnail",
    ),
    re_path(
        (r"^image/(?P<instance_id>[.0-9A-Za-z_=\-]+)/$"),
        handle_original_image,
        name="original-image",
    ),
    re_path(r"^\.well-known/jwks.json$", jwks, name="jwks"),
]

if settings.DEBUG:
    from .core import views

    urlpatterns += static(
        "/media/", view=serve_media_view, document_root=settings.MEDIA_ROOT
    ) + [
        re_path(r"^static/(?P<path>.*)$", serve),
        re_path(r"^$", views.home, name="home"),
    ]

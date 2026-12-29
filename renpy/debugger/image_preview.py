# Copyright 2026 Akiba <dev@akiba.at>
#
# Permission is hereby granted, free of charge, to any person
# obtaining a copy of this software and associated documentation files
# (the "Software"), to deal in the Software without restriction,
# including without limitation the rights to use, copy, modify, merge,
# publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be
# included in all copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
# EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
# MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
# NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE
# LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
# OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
# WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

import base64
import io

import renpy
from renpy.gl2.gl2draw import GL2Draw

MAX_PREVIEW_DIMENSION = 2048


def fit_size(width: float, height: float, max_width: int, max_height: int) -> tuple[int, int]:
    width = max(1.0, width)
    height = max(1.0, height)
    scale = min(1.0, max(1, max_width) / width, max(1, max_height) / height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def preview_renderer() -> GL2Draw:
    draw = renpy.display.draw
    if draw is None:
        raise RuntimeError("Display is not initialized yet")
    if isinstance(draw, GL2Draw):
        return draw

    raise RuntimeError(f"Image previews require the GL2 renderer. The game is using {type(draw).__name__}.")


def render_preview(
    image_name: list[str] | tuple[str, ...] | str,
    max_width: int = 480,
    max_height: int = 260,
):
    draw = preview_renderer()

    max_width = max(1, min(MAX_PREVIEW_DIMENSION, max_width))
    max_height = max(1, min(MAX_PREVIEW_DIMENSION, max_height))

    if isinstance(image_name, (list, tuple)):
        tokens = tuple(str(i) for i in image_name if i)
        if not tokens:
            raise ValueError("image_name is required")
        ref = renpy.display.image.ImageReference(tokens)
        try:
            ok = ref.find_target()
        except renpy.game.CONTROL_EXCEPTIONS:
            raise
        except Exception as e:
            raise ValueError(str(e)) from e
        if not ok or ref.target is None:
            raise ValueError(f"Image not found: {' '.join(tokens)}")
        displayable = ref.target
    elif isinstance(image_name, str) and image_name.strip():
        displayable = renpy.easy.displayable(image_name)
    else:
        raise ValueError("image_name is required")

    screen_w = renpy.config.screen_width
    screen_h = renpy.config.screen_height
    render = renpy.display.render.render(displayable, screen_w, screen_h, 0.0, 0.0)

    if render.width <= 0 or render.height <= 0:
        raise ValueError("Image rendered with empty dimensions")

    size = fit_size(render.width, render.height, max_width, max_height)
    preview = render

    if render.width > screen_w or render.height > screen_h:
        fit = fit_size(render.width, render.height, min(size[0], screen_w), min(size[1], screen_h))
        scaled = renpy.display.transform.Transform(displayable, xysize=fit)
        preview = renpy.display.render.render(scaled, screen_w, screen_h, 0.0, 0.0)

    draw_per_virt = getattr(draw, "draw_per_virt", None)
    drawable_size = getattr(draw, "drawable_size", None)
    if (
        (isinstance(draw_per_virt, (int, float)) and draw_per_virt <= 0)
        or (
            isinstance(drawable_size, tuple)
            and len(drawable_size) == 2
            and (drawable_size[0] <= 0 or drawable_size[1] <= 0)
        )
    ):
        raise RuntimeError("Game window is minimized or has zero size")

    surface = draw.screenshot(preview)

    surf_w, surf_h = surface.get_size()
    if surf_w <= 0 or surf_h <= 0:
        raise RuntimeError("Image preview captured an empty surface")

    if (surf_w, surf_h) != size:
        surface = renpy.display.scale.smoothscale(surface, size)

    with io.BytesIO() as buffer:
        renpy.display.module.save_png(surface, buffer, 0)
        data = buffer.getvalue()

    return {
        "pngBase64": base64.b64encode(data).decode("ascii"),
        "width": size[0],
        "height": size[1],
        "naturalWidth": round(render.width),
        "naturalHeight": round(render.height),
    }

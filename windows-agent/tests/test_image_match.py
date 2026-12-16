"""以图找图（引用、撤回图片时在聊天里找缩略图，引用后在输入框里核对缩略图）：用画出来的假截图跑真的 opencv 比对。"""

import random
from types import SimpleNamespace

import pytest

pytest.importorskip("cv2")

from PIL import Image, ImageDraw

from wecom_agent import ui


def document(seed: int, width: int, height: int) -> Image.Image:
    """白底、一行行细字的截图（像报表、错误提示那种，最难对：缩放差几个像素分数就掉下去）。"""
    rng = random.Random(seed)
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    for top in range(10, height - 16, 21):
        x = 16
        while x < width - 120:
            n = rng.randint(30, 150)
            draw.rectangle((x, top, x + n, top + 8), fill=(rng.randint(40, 120),) * 3)
            x += n + rng.randint(8, 30)
    draw.rectangle((6, 3, width - 7, height - 5), outline=(200, 200, 200))
    return image


def driver() -> ui.WeComDriver:
    d = ui.WeComDriver.__new__(ui.WeComDriver)
    d._image_best = None
    return d


def test_finds_wide_screenshot_between_coarse_steps(tmp_path):
    # 真机 12-07 东北证券：624×114 的截图在聊天里显示成 482 宽，粗找挨着的两步 467、504 都对不上，白翻 20 屏
    path = tmp_path / "图片.png"
    document(1, 624, 114).save(path)
    chat = Image.new("RGB", (1508, 832), (245, 245, 245))
    chat.paste(Image.open(path).resize((482, 88), Image.LANCZOS), (32, 690))
    box = (870, 200, 2378, 1032)
    d = driver()
    assert d._locate_image(box, chat, path, own=False) == (902, 890, 1384, 978)
    assert d._image_best >= 0.95
    assert d._locate_image(box, chat, path, own=True) is None  # 别人发的图不会当成自己发的


def compose(picture: Image.Image, width: int, visible: int = 44) -> Image.Image:
    """引用图片后的输入框：卡片是整张缩小，但上面一大截被工具栏挡住，只露出最下面 visible 像素。"""
    height = round(width * picture.size[1] / picture.size[0])
    canvas = Image.new("RGB", (1508, 767), (250, 250, 250))
    canvas.paste(picture.resize((width, height), Image.LANCZOS), (80, 75 + visible - height))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, 0, 1508, 74), fill=(245, 245, 245))
    for i in range(8):
        draw.ellipse((20 + i * 60, 25, 50 + i * 60, 55), outline=(90, 90, 90), width=3)
    return canvas


@pytest.mark.parametrize("width", [503, 696])
def test_quote_bar_thumbnail_only_bottom_visible(tmp_path, width):
    # 真机 12-08 中意人寿-数仓AI：1585×274 的截图在输入框里缩成宽 696，只露出最下面约 44 像素；
    # 整张去比最高 0.49，只拿最下面一段比 0.98~0.99
    path = tmp_path / "图片_55117239.png"
    document(2, 1585, 274).save(path)
    box = (870, 1033, 2378, 1800)
    d = driver()
    found = d._locate_image(box, compose(Image.open(path), width), path, own=None, tail=ui.BAR_TAIL,
                            step=ui.BAR_STEP, peaks=ui.BAR_PEAKS)
    assert found is not None and abs(found[0] - (870 + 80)) <= 8, (found, d._image_best)
    # 整张去比对不上（上面被挡住了）
    assert d._locate_image(box, compose(Image.open(path), width), path, own=None) is None
    # 输入框里是别的图（右键点到了旁边那条）：对不上，不算引用上
    other = compose(document(3, 1585, 274), width)
    assert d._locate_image(box, other, path, own=None, tail=ui.BAR_TAIL, step=ui.BAR_STEP,
                           peaks=ui.BAR_PEAKS) is None


@pytest.mark.parametrize("left,width,visible", [(0.2477, 233, 15), (0.2898, 233, 14), (0.2477, 101, 17)])
def test_quote_bar_short_thumbnail(tmp_path, left, width, visible):
    # 真机 12-16 2 号机输入框高 150，工具栏下只露出图片的最后 15 行，再往下 12 行是卡片留白。
    d = driver()
    d.cfg = ui.UIConfig(header_left=left, header_bottom=0.0824, input_y=0.8617)
    box = d._compose_box(ui.Rect(0, 0, 1280, 752))
    path = tmp_path / "报表.png"
    size = (1078, 278) if width == 233 else (828, 492)
    picture = document(2, *size)
    picture.save(path)
    quote = SimpleNamespace(msg_type="image", image=path)

    def bar(image):
        canvas = Image.new("RGB", (box[2] - box[0], box[3] - box[1]), "white")
        draw = ImageDraw.Draw(canvas)
        for x in range(20, 350, 40):
            draw.ellipse((x, 10, x + 18, 28), outline="gray", width=2)
        draw.rectangle((21, 40, 280, 40 + visible + 11), fill=(247, 247, 248))
        draw.rectangle((21, 40, 23, 40 + visible + 11), fill=(224, 224, 227))
        height = round(width * image.height / image.width)
        thumb = image.resize((width, height), Image.LANCZOS)
        canvas.paste(thumb.crop((0, height - visible, width, height)), (33, 40))
        return canvas

    shot = bar(picture)
    assert d._looks_quoted([], quote, (box, shot))
    found = d._locate_image(box, shot, path, own=None, tail=ui.BAR_TAIL, step=ui.BAR_STEP, peaks=ui.BAR_PEAKS)
    assert found == (box[0] + 33, 642, box[0] + 33 + width, 642 + visible)
    assert d._image_best >= ui.RECALL_IMAGE_SCORE
    wrong = bar(document(3, *size))
    # 卡片外面即使有同一张图，也不能当成引用对了。
    wrong.paste(shot.crop((33, 40, 33 + width, 40 + visible)), (400, 90))
    assert not d._looks_quoted([], quote, (box, wrong))
    assert d._image_best < ui.RECALL_IMAGE_SCORE


def test_quote_bar_too_little_visible_does_not_keep_previous_score(tmp_path):
    path = tmp_path / "报表.png"
    picture = document(2, 1078, 278)
    picture.save(path)
    frame = Image.new("RGB", (963, 150), "white")
    frame.paste((247, 247, 248), (21, 40, 281, 58))
    frame.paste(picture.resize((233, 60), Image.LANCZOS).crop((0, 54, 233, 60)), (33, 40))
    d = driver()
    d._image_best = 0.98  # 刚才在聊天区找到了
    assert not d._bar_image((317, 602, 1280, 752), frame, SimpleNamespace(image=path))
    assert d._image_best == 0.0


def test_quote_image_checks_inside_dark_border(tmp_path):
    # 真机 12-16 2 号机的图顶上有一条深色横线，缩小后能把聊天里无关的线认成一整张图。
    path = tmp_path / "带顶栏的截图.png"
    picture = Image.new("RGB", (1200, 384), "white")
    draw = ImageDraw.Draw(picture)
    draw.rectangle((0, 0, 1199, 4), fill=(20, 20, 20))
    for x, y, n in [(35, 35, 200), (300, 50, 110), (40, 150, 20), (310, 320, 130),
                    (620, 160, 140), (720, 270, 200), (1050, 90, 77)]:
        draw.rectangle((x, y, x + n, y + 9), fill=(210, 210, 210))
    picture.save(path)
    box = (317, 61, 1280, 602)
    chat = Image.new("RGB", (963, 541), (245, 247, 250))
    ImageDraw.Draw(chat).line((11, 128, 251, 128), fill=(113, 113, 113))
    d = driver()
    assert d._locate_image(box, chat, path, own=False) is None
    assert d._image_best < ui.RECALL_IMAGE_SCORE
    for width in (107, 135, 241):  # 真有小图仍能认出，241 夹在两次粗找之间
        frame = chat.copy()
        height = round(width * picture.height / picture.width)
        frame.paste(picture.resize((width, height), Image.LANCZOS), (9, 240))
        assert d._locate_image(box, frame, path, own=False) == (326, 301, 326 + width, 301 + height)
    # 反过来，里面相同却少了整条顶栏也不能通过。
    draw.rectangle((0, 0, 1199, 4), fill="white")
    chat.paste(picture.resize((135, 43), Image.LANCZOS), (9, 240))
    assert d._locate_image(box, chat, path, own=False) is None

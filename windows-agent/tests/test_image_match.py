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


def test_chat_tiny_match_does_not_hide_wide_image(tmp_path):
    # 真机 12-16：43×12 的局部抢先过线，整张图比半个聊天区还宽。
    picture = document(11, 1000, 300)
    path = tmp_path / "宽报表.png"
    picture.save(path)
    chat = Image.new("RGB", (760, 360), (245, 247, 250))
    chat.paste(picture.resize((46, 14), Image.LANCZOS), (16, 290))
    box = (100, 50, 860, 410)
    d = driver()
    assert d._locate_image(box, chat, path, own=False) is None
    chat.paste(picture.resize((600, 180), Image.LANCZOS), (12, 0))
    assert d._locate_image(box, chat, path, own=False) == (112, 50, 712, 230)
    assert d._image_best >= 0.95


@pytest.mark.parametrize("dw,dh,stretch", [(0, 2, 0), (0, -2, 0), (3, 0, 0), (-3, 0, 0), (0, 0, 2)])
def test_chat_wide_image_tolerates_imprecise_bounds(tmp_path, dw, dh, stretch):
    # 12-16 审查：描边、底色和缩图取整会让量到的宽高差几像素。图比整图搜索上限还宽。
    picture = document(15, 1000, 300)
    path = tmp_path / "带边报表.png"
    picture.save(path)
    bg = (245, 247, 250)
    chat = Image.new("RGB", (760, 360), bg)
    x, y, w, h = 130, 70, 550, 165 + stretch
    chat.paste(picture.resize((w, h), Image.LANCZOS), (x, y))
    if dw:
        chat.paste("gray" if dw > 0 else bg, (x + w + min(dw, 0), y, x + w + max(dw, 0), y + h))
    if dh:
        chat.paste("gray" if dh > 0 else bg, (x, y + h + min(dh, 0), x + w, y + h + max(dh, 0)))
    d = driver()
    found = d._locate_recall((0, 0, 760, 360), chat, "图片", path)
    assert found and all(abs(a - b) <= 3 for a, b in zip(found, (x, y, x + w, y + h))), (found, d._image_best)
    assert d._image_best > ui.RECALL_IMAGE_SCORE


def test_chat_finds_wide_image_without_visible_outline(tmp_path):
    # 白底和聊天背景相同，开运算去掉细字后量不到整块，仍要在两个粗找宽度之间找到它。
    picture = document(16, 1150, 390)
    path = tmp_path / "无外框.png"
    picture.save(path)
    chat = Image.new("RGB", (960, 480), "white")
    chat.paste(picture.resize((565, 192), Image.LANCZOS), (12, 130))
    d = driver()
    assert d._locate_image((0, 0, 960, 480), chat, path, own=False) == (12, 130, 577, 322)
    assert d._image_best > ui.RECALL_IMAGE_SCORE


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("visible", [90, 36])
def test_chat_dark_title_alone_is_not_the_image(tmp_path, own, visible):
    # 真机 12-16：大片白底，只有顶栏和分隔线相似也能过线。
    picture = Image.new("RGB", (900, 300), "white")
    draw = ImageDraw.Draw(picture)
    draw.rectangle((0, 0, 899, 26), fill=(30, 30, 30))
    blank = picture.copy()
    for i in range(6):
        draw.rectangle((40 + 92 * i, 55 + 30 * i, 180 + 92 * i, 64 + 30 * i), fill=(188, 188, 188))
    path = tmp_path / "提示.png"
    picture.save(path)
    chat = Image.new("RGB", (680, 300), (245, 247, 250))
    x = 340 if own else 14
    y = 300 - visible
    box = (0, 0, 680, 300)
    d = driver()
    chat.paste(blank.resize((270, 90), Image.LANCZOS), (x, y))
    assert d._locate_image(box, chat, path, own=own) is None
    assert d._image_best < ui.RECALL_IMAGE_SCORE
    chat.paste(picture.resize((270, 90), Image.LANCZOS), (x, y))
    assert d._locate_image(box, chat, path, own=own) == (x, y, x + 270, 300)


@pytest.mark.parametrize("own,at_top,margin", [(True, True, 17), (False, True, 0),
                                             (False, False, 4), (True, False, 0)])
def test_chat_returns_only_visible_part_at_edge(tmp_path, own, at_top, margin):
    # 真机 12-16：截图还带着群名下的横线，露出的图从横线下一行才开始。
    picture = document(12, 960, 320)
    path = tmp_path / "部分可见.png"
    picture.save(path)
    chat = Image.new("RGB", (700, 340), (245, 247, 250))
    x = 290 if own else 10
    y = margin if at_top else 340 - margin - 76
    chat.paste(picture.resize((390, 130), Image.LANCZOS), (x, y - 54 if at_top else y))
    if margin:
        draw = ImageDraw.Draw(chat)
        line = margin - 1 if at_top else 340 - margin
        if at_top:
            draw.rectangle((0, 0, 699, line), fill=(245, 247, 250))
        else:
            draw.rectangle((0, line, 699, 339), fill="white")
        draw.line((0, line, 699, line), fill=(228, 231, 235))
    box = (80, 125, 780, 465)
    d = driver()
    found = d._locate_image(box, chat, path, own=own)
    assert found == (80 + x, 125 + y, 80 + x + 390, 125 + y + 76)
    assert ui.click_spot([], found) == (80 + x + 195, 125 + y + 38)
    assert d._locate_image(box, chat, path, own=not own) is None


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("at_top", [True, False])
@pytest.mark.parametrize("gap", [1, 3])
def test_chat_cut_image_a_few_rows_from_edge(tmp_path, own, at_top, gap):
    # 12-16 审查：被截的图离群名下的横线或输入框上沿差一两行，也要只比露出的部分认出来。
    picture = document(17, 960, 320)
    path = tmp_path / "离边几行.png"
    picture.save(path)
    chat = Image.new("RGB", (700, 340), (245, 247, 250))
    draw = ImageDraw.Draw(chat)
    draw.line((0, 10, 699, 10), fill=(228, 231, 235))
    draw.line((0, 329, 699, 329), fill=(228, 231, 235))
    thumb = picture.resize((390, 130), Image.LANCZOS)
    x = 290 if own else 10
    y = 11 + gap if at_top else 329 - gap - 76
    chat.paste(thumb.crop((0, 54, 390, 130) if at_top else (0, 0, 390, 76)), (x, y))
    box = (80, 125, 780, 465)
    d = driver()
    assert d._locate_image(box, chat, path, own=own) == (80 + x, 125 + y, 80 + x + 390, 125 + y + 76)
    assert d._locate_image(box, chat, path, own=not own) is None


@pytest.mark.parametrize("visible,top", [(12, 0), (40, 0), (90, 120)])
def test_chat_ignores_too_little_or_unanchored_fragment(tmp_path, visible, top):
    picture = document(13, 900, 300)
    path = tmp_path / "露出一截.png"
    picture.save(path)
    chat = Image.new("RGB", (680, 300), (245, 247, 250))
    thumb = picture.resize((450, 150), Image.LANCZOS)
    chat.paste(thumb.crop((0, 150 - visible, 450, 150)), (200, top))
    d = driver()
    d._image_best = 0.99
    assert d._locate_image((0, 0, 680, 300), chat, path, own=True) is None
    assert d._image_best < ui.RECALL_IMAGE_SCORE


@pytest.mark.parametrize("own", [False, True])
def test_chat_skips_thumbnail_inside_reply_but_keeps_standalone_copy(tmp_path, own):
    # 真机 12-16：回复里的同图也能得 0.99，右键它会引用到回复。
    picture = document(14, 900, 300)
    path = tmp_path / "对照图.png"
    picture.save(path)
    thumb = picture.resize((216, 72), Image.LANCZOS)
    chat = Image.new("RGB", (680, 360), (245, 247, 250))
    x = 390 if own else 10
    draw = ImageDraw.Draw(chat)
    draw.rectangle((x, 20, x + 259, 166), fill=(228, 231, 235))
    draw.rectangle((x + 12, 34, x + 14, 128), fill=(208, 210, 214))
    draw.rectangle((x + 20, 142, x + 130, 150), fill="gray")
    chat.paste(thumb, (x + 24, 56))
    box = (0, 0, 680, 360)
    d = driver()
    assert d._locate_image(box, chat, path, own=own) is None
    chat.paste(thumb, (x, 220))
    assert d._locate_image(box, chat, path, own=own) == (x, 220, x + 216, 292)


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


def image_card(thumb, pad=12, clipped=False):
    frame = Image.new("RGB", (thumb.width + 12 * pad, thumb.height + 8 * pad), "white")
    top = 3 * pad
    y = top if clipped else top + pad
    frame.paste((247, 247, 248), (pad, top, thumb.width + 3 * pad, y + thumb.height + pad))
    frame.paste(thumb, (2 * pad, y))
    return frame


@pytest.mark.parametrize("size,crop,bounds", [
    ((400, 1000), (0, 400, 400, 600), (120, 60)),  # 竖图取中间一段
    ((1000, 400), (300, 0, 700, 400), (80, 80)),   # 横图只露出中间
    ((1000, 400), (0, 0, 1000, 400), (201, 80)),  # 取整造成的比例偏差，整张缩小
])
def test_quote_bar_uses_the_measured_aspect(tmp_path, size, crop, bounds, caplog):
    picture = document(51, *size)
    path = tmp_path / "示意图.png"
    picture.save(path)
    frame = image_card(picture.crop(crop).resize(bounds, Image.LANCZOS))
    box = (0, 0, *frame.size)
    d = driver()
    quote = SimpleNamespace(image=path, msg_type="image")
    with caplog.at_level("INFO", logger="wecom_agent"):
        assert d._bar_image(box, frame, quote)
    assert d._image_best >= ui.RECALL_IMAGE_SCORE == 0.85
    assert "相似度" in caplog.text and f"{bounds[0]}×{bounds[1]}" in caplog.text
    assert ("正中" if crop[0] or crop[1] else "整张") in caplog.text
    document(63, *size).save(path)
    # 即使 OCR 读到了「图片」和自动 @，错图也不能过。
    lines = [ui.OcrLine("图片", 20, 20, 62, 36), ui.OcrLine("@甲", 20, 86, 55, 106)]
    assert not d._looks_quoted(lines, quote, (box, frame))
    assert d._image_best < ui.RECALL_IMAGE_SCORE


@pytest.mark.parametrize("scale", [1, 2])
def test_quote_bar_portrait_min_width_and_clipped_bottom(tmp_path, scale):
    # 卡片给竖长图一个最小宽度，上方被工具栏遮住，仅余底部四分之一。
    picture = document(37, 540, 1440)
    path = tmp_path / "竖图.png"
    picture.save(path)
    w, h = 45 * scale, 60 * scale
    thumb = picture.resize((w, h), Image.LANCZOS)
    frame = image_card(thumb.crop((0, h * 3 // 4, w, h)), 12 * scale, clipped=True)
    d = driver()
    quote = SimpleNamespace(image=path)
    assert d._bar_image((0, 0, *frame.size), frame, quote)
    assert d._image_best >= ui.RECALL_IMAGE_SCORE
    # 同样的最小宽度，工具栏没有遮挡时应按完整缩略图比。
    full = image_card(thumb, 12 * scale)
    assert d._bar_image((0, 0, *full.size), full, quote)
    document(68, 540, 1440).save(path)
    assert not d._bar_image((0, 0, *frame.size), frame, quote)
    assert not d._bar_image((0, 0, *full.size), full, quote)


def test_quote_bar_wider_than_half_compose_only_checks_inside_card(tmp_path):
    picture = document(7, 1600, 200)
    path = tmp_path / "宽图.png"
    picture.save(path)
    thumb = picture.resize((480, 60), Image.LANCZOS).crop((0, 45, 480, 60))
    frame = image_card(thumb, clipped=True)
    d = driver()
    quote = SimpleNamespace(image=path)
    assert d._bar_image((0, 0, *frame.size), frame, quote)
    wrong = image_card(document(24, 1600, 200).resize((480, 60), Image.LANCZOS).crop((0, 45, 480, 60)),
                       clipped=True)
    wrong.paste(thumb, (32, 83))
    assert not d._bar_image((0, 0, *frame.size), wrong, quote)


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


def tinted(image: Image.Image) -> Image.Image:
    """右键选中后蒙上的那层蓝：真机 12-22 只有蓝色通道是均匀地变（约 0.75 倍加 60），红、绿不是。"""
    red, green, blue = image.split()
    return Image.merge("RGB", (red.point(lambda v: 120 + abs(v - 128) // 2), green.point(lambda v: 150 + abs(v - 110) // 3),
                               blue.point(lambda v: round(v * 0.75 + 60))))


@pytest.mark.parametrize("size,shown", [((1200, 700), (420, 245)), ((624, 114), (482, 88)), ((500, 900), (180, 324))])
def test_same_picture_tells_similar_screenshots_apart(tmp_path, size, shown):
    # 引用自己发的图片时引用条是空的，只能靠聊天里那张核对：同一个页面、下半截内容不一样的，不能当成同一张。
    # 只差一行小字的缩小后分不出来（12-22 真实截图 60 次里 46 次），那种由工作台的 has_twin 先拦
    picture = document(31, *size)
    path = tmp_path / "图.png"
    picture.save(path)
    other = picture.copy()
    top = 10 + 21 * (3 if size[1] < 200 else size[1] // 42)
    other.paste(document(32, *size).crop((0, top, *size)), (0, top))
    box = (100, 50, 1100, 750)
    at = (560, 150, 560 + shown[0], 150 + shown[1])
    d = driver()

    def chat(image, height=shown[1]):
        shot = Image.new("RGB", (1000, 700), (245, 245, 245))
        shot.paste(image.resize(shown, Image.BICUBIC).crop((0, 0, shown[0], height)), (at[0] - box[0], at[1] - box[1]))
        return shot

    assert d._surely_picture(box, chat(picture), at, path)
    assert not d._surely_picture(box, chat(other), at, path)
    assert not d._surely_picture(box, chat(document(33, *size)), at, path)
    half = shown[1] // 2  # 只露出上半截
    assert d._surely_picture(box, chat(picture, half), (*at[:3], at[1] + half), path)


def test_spot_held_sees_through_tint_but_not_moves():
    picture = document(41, 1200, 700).resize((420, 245), Image.LANCZOS)
    box = (100, 50, 1100, 750)
    at = (560, 150, 980, 395)

    def chat(image, dy=0):
        shot = Image.new("RGB", (1000, 700), (245, 245, 245))
        shot.paste(image, (460, 100 + dy))
        return shot

    before = chat(picture)
    assert ui.spot_held(box, before, chat(tinted(picture)), at)
    for dy in (-70, -8, 5, 40):
        assert not ui.spot_held(box, before, chat(tinted(picture), dy), at)
    assert not ui.spot_held(box, before, chat(tinted(document(42, 1200, 700).resize((420, 245), Image.LANCZOS))), at)
    blank = Image.new("RGB", (420, 245), "white")
    assert not ui.spot_held(box, chat(blank), chat(tinted(blank)), at)  # 一片白的图看不出挪没挪


def test_same_picture_rejects_tiny_spot_and_sparse_page(tmp_path):
    # 12-22 离线核对：约 2500 宽的整页截图被找成聊天里 73×34 的一小块；几乎全白的页面和写满字的图只看一个方向时能全对上
    page = document(51, 2500, 1160)
    path = tmp_path / "整页.png"
    page.save(path)
    d = driver()
    box = (100, 50, 1100, 750)
    shot = Image.new("RGB", (1000, 700), (245, 245, 245))
    shot.paste(page.resize((73, 34), Image.LANCZOS), (460, 100))
    assert not d._surely_picture(box, shot, (560, 150, 633, 184), path)

    sparse = Image.new("RGB", (1200, 700), "white")
    full = document(52, 1200, 700)
    sparse.paste(full.crop((0, 0, 1200, 120)), (0, 0))
    sparse.save(path)
    shot.paste(full.resize((420, 245), Image.LANCZOS), (460, 100))
    assert not d._surely_picture(box, shot, (560, 150, 980, 395), path)
    shot.paste(sparse.resize((420, 245), Image.LANCZOS), (460, 100))
    assert d._surely_picture(box, shot, (560, 150, 980, 395), path)

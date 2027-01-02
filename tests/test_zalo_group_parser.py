import unicodedata

import pytest

from app.services.zalo_group_parser import (
    group_post_fingerprint,
    is_emoji_separator,
    is_sold_out_reply,
    parse_group_posts,
    quote_matches,
)

CAPTION = "Phòng trọ mới đẹp giá 4tr5\n📍 18 Lê Lợi, Quận 1\n☎️ 0901234567"
OTHER = "Cho thuê căn hộ giá 5tr\n📍 20 Nguyễn Trãi, Hà Nội"


def message(msg_id, text="", images=(), **extra):
    return dict(
        msg_id=msg_id, sender="CTV", text=text, image_urls=list(images), **extra
    )


@pytest.mark.parametrize(
    "separator", ["🍊🍊🍊", "🔥🔥🔥", "✨✨✨", "☆ ━━━━━ ☆", "🧡💛💙"]
)
@pytest.mark.parametrize("image_first", [True, False])
def test_separator_splits_both_image_caption_orders(separator, image_first):
    pair = [
        message("img1", images=["https://cdn.test/room12345.jpg"]),
        message("caption1", CAPTION),
    ]
    if not image_first:
        pair.reverse()
    posts = parse_group_posts(
        pair + [message("sep", separator), message("caption2", OTHER)]
    )
    assert len(posts) == 2
    assert posts[0].raw_caption == CAPTION
    assert posts[0].image_urls == ["https://cdn.test/room12345.jpg"]
    assert set(posts[0].message_ids) == {"img1", "caption1"}
    assert posts[1].raw_caption == OTHER


@pytest.mark.parametrize("text", ["  ", "", "Phòng đẹp", "4tr5", "1️⃣", "📍 18 Lê Lợi"])
def test_separators_cannot_contain_words_or_digits_or_be_empty(text):
    assert not is_emoji_separator(text)


@pytest.mark.parametrize("image_first", [True, False])
def test_complete_posts_without_separator_do_not_mix_rooms(image_first):
    first = [message("i1", images=["a.jpg"]), message("c1", CAPTION)]
    second = [message("i2", images=["b.jpg"]), message("c2", OTHER)]
    if not image_first:
        first.reverse()
        second.reverse()
    posts = parse_group_posts(first + second)
    assert [(p.raw_caption, p.image_urls) for p in posts] == [
        (CAPTION, ["a.jpg"]),
        (OTHER, ["b.jpg"]),
    ]


def test_noise_system_messages_and_image_only_blocks_are_ignored():
    posts = parse_group_posts(
        [
            message("sys", CAPTION, is_system=True),
            message("noise", "chào cả nhà"),
            message("orphan", images=["sticker.png"]),
            message("sep", "🔥🔥🔥"),
            message("caption", CAPTION),
            message("thanks", "cảm ơn chị"),
            message("photo", images=["room.jpg"]),
        ]
    )
    assert len(posts) == 1
    assert posts[0].raw_caption == CAPTION
    assert posts[0].image_urls == ["room.jpg"]


@pytest.mark.parametrize("react_on", ["caption", "photo"])
@pytest.mark.parametrize("reaction", ["😡", "angry", "reaction-angry"])
def test_angry_reaction_marks_corresponding_post_sold_out(react_on, reaction):
    items = [message("caption", CAPTION), message("photo", images=["room.jpg"])]
    next(item for item in items if item["msg_id"] == react_on)["reactions"] = [reaction]
    posts = parse_group_posts(
        items + [message("sep", "✨✨✨"), message("other", OTHER)]
    )
    assert posts[0].sold_out
    assert not posts[1].sold_out


def test_reply_to_image_marks_only_quoted_room_sold_out():
    items = [
        message("photo1", images=["room1.jpg"]),
        message("caption1", CAPTION),
        message("sep", "🔥🔥🔥"),
        message("photo2", images=["room2.jpg"]),
        message("caption2", OTHER),
        message("reply", "hết nha", quoted_msg_id="photo1", quoted_text="[Hình ảnh]"),
    ]
    posts = parse_group_posts(items)
    assert len(posts) == 2
    assert posts[0].sold_out
    assert not posts[1].sold_out
    assert "hết nha" not in posts[1].raw_caption


@pytest.mark.parametrize(
    "text",
    [
        "hết nha",
        "hết phòng",
        "hết rồi",
        "hết nhé",
        "hết căn",
        "đã cọc",
        "đã chốt",
        "full phòng",
        "ngưng nhận",
        "ngưng bán",
        "tạm hết",
        "hết",
        "hết r",
    ],
)
def test_quoted_sold_out_phrases_are_recognized(text):
    assert is_sold_out_reply(message("r", text, quoted_msg_id="photo"))


@pytest.mark.parametrize(
    "text",
    [
        "không hết nha",
        "chưa hết",
        "hết bao nhiêu tiền?",
        "bao giờ hết phòng?",
        "chào cả nhà",
        "chưa ai đặt cọc",
    ],
)
def test_questions_negated_and_unquoted_messages_do_not_mark_sold_out(text):
    assert not is_sold_out_reply(message("r", text, quoted_msg_id="photo"))
    assert not is_sold_out_reply(message("r", "hết nha"))


def test_quote_id_has_priority_over_text_fallback():
    items = [message("caption", CAPTION)]
    assert quote_matches(items, message("r", "hết nha", quoted_msg_id="caption"))
    assert not quote_matches(
        items, message("r", "hết nha", quoted_msg_id="different", quoted_text=CAPTION)
    )


def test_quote_image_and_meaningful_caption_snippet_fallbacks():
    items = [
        message(
            "photo", images=["https://cdn.test/original/room12345678.jpg?token=one"]
        ),
        message("c", CAPTION),
    ]
    assert quote_matches(
        items,
        message(
            "r",
            "hết nha",
            quoted_image_urls=["https://cdn.test/thumb/room12345678.jpg?token=two"],
        ),
    )
    assert quote_matches(
        items,
        message(
            "r",
            "hết nha",
            quoted_text="Phòng trọ mới đẹp giá 4tr5",
            quoted_sender="CTV",
        ),
    )
    assert not quote_matches(items, message("r", "hết nha", quoted_text="[Hình ảnh]"))
    assert not quote_matches(
        items, message("r", "hết nha", quoted_text=CAPTION, quoted_sender="Khác")
    )


def test_quote_image_identity_preserves_id_and_unknown_query_parameters():
    items = [
        message(
            "photo",
            images=["https://photo.zadn.vn/image?id=roomA&view=detail&token=old&w=400"],
        )
    ]
    for url in [
        "https://photo.zadn.vn/image?id=roomB&view=detail&token=new&w=120",
        "https://photo.zadn.vn/image?id=roomA&view=different&token=new&w=120",
    ]:
        assert not quote_matches(
            items, message("r", "hết nha", quoted_image_urls=[url])
        )
    assert quote_matches(
        items,
        message(
            "r", "hết nha",
            quoted_image_urls=[
                "https://photo.zadn.vn/image?id=roomA&view=detail&token=new&w=120"
            ],
        ),
    )
    assert not quote_matches(
        [message("photo", images=["blob:https://chat.zalo.me/roomA"])],
        message("r", "hết nha", quoted_image_urls=["blob:https://chat.zalo.me/roomB"]),
    )


def test_quote_matches_saved_server_id_alias_after_original_leaves_viewport():
    saved = [message(
        "client-id", CAPTION, msg_id_aliases=["client-id", "server-id", "server-id@client-id_sender_group"]
    )]
    for alias in ["client-id", "server-id", "server-id@client-id_sender_group"]:
        assert quote_matches(
            saved, message("reply", "hết nha", quoted_msg_id=alias, quoted_text="[Hình ảnh]")
        )
    assert not quote_matches(
        saved, message("reply", "hết nha", quoted_msg_id="other-id", quoted_text=CAPTION)
    )


def test_ambiguous_quote_snippet_does_not_mark_any_room():
    repeated = "Phòng trọ mới đẹp giá 4tr5"
    posts = parse_group_posts(
        [
            message("c1", CAPTION),
            message("s", "✨"),
            message("c2", CAPTION + "\nCó ban công"),
            message("r", "hết nha", quoted_text=repeated),
        ]
    )
    assert len(posts) == 2
    assert not any(post.sold_out for post in posts)


def test_fingerprint_normalizes_unicode_and_whitespace_but_is_group_specific():
    first = group_post_fingerprint("sai_gon", CAPTION)
    assert first == group_post_fingerprint(
        "sai_gon", unicodedata.normalize("NFD", "  " + CAPTION.replace(" ", "  "))
    )
    assert first != group_post_fingerprint("ha_noi", CAPTION)
    assert first != group_post_fingerprint("sai_gon", OTHER)


def test_messages_with_previously_saved_images_can_be_grouped():
    posts = parse_group_posts(
        [
            message("photo", image_paths=["rooms/12/room.jpg"]),
            message("caption", CAPTION),
        ]
    )
    assert len(posts) == 1
    assert posts[0].message_ids == ["photo", "caption"]
    assert posts[0].image_paths == ["rooms/12/room.jpg"]


def test_go_dau_captions_pair_with_following_albums_without_rental_price():
    first = (
        "178 Gò Dầu, Phường Tân Sơn Nhì, Quận Tân Phú, Thành phố Hồ Chí Minh\n"
        "- thang máy cho nuôi thú\n"
        "#3tr7 - sẵn máy lạnh cửa sổ trời thang máy\n"
        "Điện: 3,500/kWh\nNước: 80,000/ng\nXe: 100,000/xe\n"
        "Quản lý: 80,000/ph\nWifi: 50,000/ph"
    )
    second = "38 gò dầu\nđiện 3k8 nước 100 xe 100 dịch vụ 150\nchưa nội thất, có kệ bếp, gác"
    posts = parse_group_posts([
        message("caption1", first),
        message("album", images=["a.jpg", "b.jpg", "c.jpg"]),
        message("separator", "🌻🌻🌻🌻🌻🌻🌻🌻🌻"),
        message("caption2", second),
        message("photo", images=["d.jpg"]),
    ])
    assert [(post.raw_caption, post.image_urls) for post in posts] == [
        (first, ["a.jpg", "b.jpg", "c.jpg"]),
        (second, ["d.jpg"]),
    ]


@pytest.mark.parametrize(
    "caption",
    [
        "Điện 3k8 nước 100, dịch vụ 150",
        "Chưa nội thất, có kệ bếp, gác",
        "38 Gò Dầu, có thang máy",
        "📍 38 Gò Dầu\nCó ban công",
        "WC riêng, giờ giấc tự do",
        "Cho nuôi thú và có cửa sổ",
    ],
)
def test_cost_and_amenity_signals_accept_room_details_without_price(caption):
    posts = parse_group_posts([message("caption", caption), message("photo", images=["room.jpg"])])
    assert len(posts) == 1
    assert posts[0].raw_caption == caption
    assert posts[0].image_urls == ["room.jpg"]


@pytest.mark.parametrize(
    "text",
    [
        "Điện nước hôm nay tính thế nào chị?",
        "38 gò dầu có thang máy không?",
        "38 Gò Dầu giá 3tr7 có máy lạnh không?",
        "Wifi wifi wifi cả nhà ơi",
        "Cảm ơn chị, em nhận được rồi nhé",
        "Em đi xem phim rồi về nhé",
        "Điện thoại em bị hỏng xe rồi",
        "điện nước",
    ],
)
def test_amenity_matching_ignores_questions_repeated_words_and_chatter(text):
    assert parse_group_posts([message("noise", text), message("photo", images=["room.jpg"])]) == []


HINTED_SAMPLE = (
    "📍Hoàng Văn Thụ giao Sầm Sơn - Phường 2 - Tân Bình\n\n"
    "#3tr190k  gác, bancol máy lạnh\n\n"
    "* GIỜ GIẤC TỰ DO, Máy giặt chung\n\n"
    "Ngay sân bay thuận tiện di chuyển các quận lân cận\n\n"
    " 📲 0798366897 zalo cho Lam"
)


@pytest.mark.parametrize("image_first", [True, False])
@pytest.mark.parametrize("standalone", [True, False])
def test_posting_hint_stays_with_room_before_separator(image_first, standalone):
    hint = "ĐĂNG BÀI - RẢI CMT DẠO 👉🏻 Tân Bình - Tân Phú - quận 11"
    caption = HINTED_SAMPLE if standalone else HINTED_SAMPLE + "\n" + hint
    items = [message("photo", images=["a.jpg", "b.jpg"]), message("caption", caption)]
    if not image_first:
        items.reverse()
    if standalone:
        items.append(message("posting-hint", hint))
    posts = parse_group_posts(
        items + [message("separator", "🌻🌻🌻🌻🌻"), message("next-room", OTHER),
                 message("next-photo", images=["other.jpg"])]
    )
    assert len(posts) == 2
    assert posts[0].raw_caption == HINTED_SAMPLE + "\n" + hint
    assert posts[0].image_urls == ["a.jpg", "b.jpg"]
    assert ("posting-hint" in posts[0].message_ids) is standalone
    assert posts[1].raw_caption == OTHER
    assert posts[1].image_urls == ["other.jpg"]


def test_posting_hint_alone_is_not_a_room_or_next_room_caption():
    hint = "ĐĂNG BÀI - RẢI CMT DẠO 👉 Tân Bình - Tân Phú - quận 11"
    assert parse_group_posts([message("hint", hint), message("photo", images=["a.jpg"])]) == []
    posts = parse_group_posts([message("hint", hint), message("separator", "🌻🌻🌻"),
                              message("caption", CAPTION), message("photo", images=["b.jpg"])])
    assert len(posts) == 1 and posts[0].raw_caption == CAPTION


def test_posting_hint_between_album_and_caption_is_kept_with_same_room():
    hint = "GỢI Ý ĐĂNG ➡️ Tân Phú - Q11"
    posts = parse_group_posts([
        message("photo", images=["room.jpg"]), message("hint", hint),
        message("caption", HINTED_SAMPLE), message("separator", "🌻🌻🌻"),
    ])
    assert len(posts) == 1
    assert posts[0].raw_caption == hint + "\n" + HINTED_SAMPLE
    assert posts[0].message_ids == ["photo", "hint", "caption"]

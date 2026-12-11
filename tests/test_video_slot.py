import engine


def test_video_slot_counts_for_history_but_is_not_a_finished_video():
    cover = {"tid": "hatch-chat-attachment-presentation-video", "hasVideo": False, "vSrc": "", "src": "blob:https://muse.ai/x"}
    assert engine._is_video_slot(cover) is True
    assert engine._is_video_att(cover) is False  # a cover still must never be delivered as the result


def test_dialog_video_is_a_real_video_and_images_are_not_slots():
    dialog = {"tid": "dialog-video", "hasVideo": True, "vSrc": "blob:https://muse.ai/y", "src": "blob:https://muse.ai/y"}
    assert engine._is_video_att(dialog) is True
    assert engine._is_video_slot({"tid": "hatch-chat-attachment-presentation-image", "src": "blob:z"}) is False

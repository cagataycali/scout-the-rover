"""Frame references in the ECoT sidecar must point at the camera the image came from."""
from tools.reasoning_log import _image_refs_from_content

IMG = {"image": {"format": "jpeg", "source": {"bytes": b"\xff\xd8\xff"}}}


def test_rover_see_both_labels_each_image():
    content = [{"text": "Captured 2 frame(s): front, rear"},
               {"text": "[front camera]"}, IMG, {"text": "[rear camera]"}, IMG]
    assert _image_refs_from_content(content, 12) == [
        "observation.images.front#frame=12", "observation.images.rear#frame=12"]


def test_rear_only_and_unlabelled_default():
    assert _image_refs_from_content([{"text": "[rear camera]"}, IMG], 3) == ["observation.images.rear#frame=3"]
    assert _image_refs_from_content([IMG], None) == ["observation.images.front#frame=?"]
    # the label carried over from an earlier block of the same message
    assert _image_refs_from_content([IMG], 5, camera="rear") == ["observation.images.rear#frame=5"]

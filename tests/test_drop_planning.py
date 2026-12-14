"""Notes a flattened channel put before the answer are not the answer."""
import pytest

from core.runtime.mission import drop_planning, strip_envelope


@pytest.mark.parametrize("reply,kept", [
    ("We need to explain the process. We can mention the classifier to classify.我目前沒有直接可用的標籤集，以下是步驟。",
     "我目前沒有直接可用的標籤集，以下是步驟。"),
    ("The user asks about #3. Just a short explanation of area_study.**Area Study** lets you draw an area.",
     "**Area Study** lets you draw an area."),
    ("We should answer plainly. We must cite it.The report covers three outlets and 12 posts.",
     "The report covers three outlets and 12 posts."),
])
def test_planning_joined_to_an_answer_is_cut(reply, kept):
    assert drop_planning(reply) == kept
    assert strip_envelope(reply) == kept


@pytest.mark.parametrize("reply", [
    "We need to see more data. The two outlets disagree on the date.",
    "I can help with that. Ask about any story.",
    "The report says so.It continues with no space, and it did not open by planning.",
    "我們需要更多資料。目前只有兩則報導。",
    "We should use mcp.catalog_rows for that.",
    '{"answer": "We need to wait.Then we go on."}',
    "",
])
def test_an_ordinary_reply_is_untouched(reply):
    assert drop_planning(reply) == reply

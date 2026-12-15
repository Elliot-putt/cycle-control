from cyclecontrol.comments import stack_retarget_prompt


def test_prompt_names_old_base_and_new_base():
    text = stack_retarget_prompt(7, "feature/slm-1", "develop")
    assert "feature/slm-1" in text
    assert "rebase --onto origin/develop" in text
    assert "requeue.sh" in text


from tests.test_feedback_dedupe import make_rig

KEY = "o/abc#7"


def test_a_stack_retarget_wakes_the_builder_once(tmp_path, monkeypatch):
    watcher, session, _fake, _clock = make_rig(tmp_path, monkeypatch)
    woken = []
    monkeypatch.setattr(watcher._sessions, "wake", lambda issue_id, text: woken.append(text))
    watcher._retarget_stack(session, KEY, 7, {"base": "feature/abc-1"})
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"})
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"})
    assert len(woken) == 1
    assert "feature/abc-1" in woken[0]


def test_a_pr_that_was_never_stacked_is_left_alone(tmp_path, monkeypatch):
    watcher, session, _fake, _clock = make_rig(tmp_path, monkeypatch)
    woken = []
    monkeypatch.setattr(watcher._sessions, "wake", lambda issue_id, text: woken.append(text))
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"})
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"})
    assert woken == []


def test_the_original_base_is_read_from_the_description_when_already_retargeted(
    tmp_path, monkeypatch
):
    watcher, session, _fake, _clock = make_rig(tmp_path, monkeypatch)
    woken = []
    monkeypatch.setattr(watcher._sessions, "wake", lambda issue_id, text: woken.append(text))
    body = "Slice 3 of 4. Stacks on feature/slm-2154-storage (slice 2).\n\nMore."
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"}, body)
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"}, body)
    assert len(woken) == 1
    assert "feature/slm-2154-storage" in woken[0]


def test_a_default_base_recorded_earlier_is_corrected_by_the_description(tmp_path, monkeypatch):
    watcher, session, _fake, _clock = make_rig(tmp_path, monkeypatch)
    woken = []
    monkeypatch.setattr(watcher._sessions, "wake", lambda issue_id, text: woken.append(text))
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"})
    body = "Stacks on feature/slm-2154-storage (slice 2)."
    watcher._retarget_stack(session, KEY, 7, {"base": "develop"}, body)
    assert len(woken) == 1

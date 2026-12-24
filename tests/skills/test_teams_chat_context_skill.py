import re
from pathlib import Path
from unittest.mock import patch

from agent import bundled_skills


def test_teams_skill_is_available_on_demand(tmp_path):
    with patch.object(bundled_skills, "get_marlow_home", return_value=tmp_path):
        paths = list(bundled_skills.iter_on_demand_skills("teams-chat-context", trusted_runtime=True))
        assert len(paths) == 1
        body = Path(paths[0]).read_text(encoding="utf-8")
        summary = re.search(r"^description: (.*)$", body, re.MULTILINE)[1]
        assert len(summary) <= 60 and summary.endswith(".")
        assert "`teams_chat_history`" in body
        assert "more=false" in body
        (tmp_path / bundled_skills.NO_BUNDLED_SKILLS_MARKER).touch()
        assert not list(bundled_skills.iter_on_demand_skills("teams-chat-context", trusted_runtime=True))

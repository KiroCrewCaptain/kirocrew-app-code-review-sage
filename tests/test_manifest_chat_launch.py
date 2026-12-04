"""The manifest's ``permissions.chatLaunch`` declares exactly the follow-up chat the page opens.

The review panel opens a follow-up session through the host's chat launcher
(``useChatLauncher().createChat``, an app launch of ``POST /api/chat/slots``), and the
gateway admits it only inside this declaration. So the declaration must cover every
follow-up the app can hand the page, or a follow-up is refused: the slot key
``followup.slot_key`` derives, the reviewer agent the review ran as, the folder the
gateway files the chat under (``ctx.chat_launch.prepare`` answers its id), and the
memory mode the page sends. It declares nothing beyond the built-in's own
declaration, which adoption holds it to. It is parsed with the host's own parser, so a
declaration the gateway would read as nothing fails here.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from code_review_sage.sage_lib import followup as FU  # noqa: N812
from code_review_sage.sage_lib import review_pool as RP  # noqa: N812

from kiro_crew.apps.chat_launch import parse_chat_launch

MANIFEST = Path(__file__).resolve().parents[1] / "app.json"
BUILTIN = Path(__file__).resolve().parent / "fixtures" / "builtin-app.json"


def _declared(manifest: Path = MANIFEST):
    raw = json.loads(manifest.read_text(encoding="utf-8"))["permissions"]["chatLaunch"]
    launch = parse_chat_launch(raw)
    assert launch is not None, f"{manifest.name}: permissions.chatLaunch does not parse"
    return launch


class TestManifestChatLaunch(unittest.TestCase):
    def test_every_follow_up_key_is_under_the_declared_prefix(self):
        launch = _declared()
        for run_id, change_id in (("run1", "GH-o-r-42"), ("r/../x", "GH-o-r-1 ../.."), ("", "")):
            self.assertTrue(launch.covers_key(FU.slot_key(run_id, change_id)), run_id)

    def test_the_reviewer_is_declared_and_nothing_beyond_the_builtins_agents(self):
        """A follow-up opens as the reviewer the review ran as.

        The built-in's follow-up could also open as the default agent, so its
        declaration names that one too; this one keeps it, since adoption compares
        the two declarations.
        """
        agents = set(_declared().agents)
        self.assertIn(RP.REVIEW_AGENT, agents)
        self.assertEqual(agents, set(_declared(BUILTIN).agents))

    def test_the_folder_and_memory_mode_are_the_ones_the_follow_up_uses(self):
        launch = _declared()
        self.assertEqual(launch.folder, FU.FOLDER_NAME)
        # ui/src/components/ReviewChat.tsx sends 'persistent' on every open and continue.
        self.assertEqual(launch.memory_modes, ("persistent",))


if __name__ == "__main__":
    unittest.main()

import argparse
import sys
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "guard"))
from harness import GuardEnv, zmlib, PLUGIN  # noqa: E402

sys.path.insert(0, str(Path(PLUGIN) / "scripts"))
import run_service  # noqa: E402


class LocalService(GuardEnv):
    def test_launcher_uses_exact_artifact_approval_and_loopback(self):
        self.manifest()
        target = Path(self.repo) / "backend/services/objectives/target"
        target.mkdir()
        jar = target / "objectives.jar"
        with zipfile.ZipFile(jar, "w") as bundle:
            bundle.writestr("BOOT-INF/classes/", "")
        args = argparse.Namespace(jar=jar.name, profile="dev", port=8094)
        plan = run_service.service_plan(self.cfg, args)
        with mock.patch.object(run_service.socket, "socket"), mock.patch.object(run_service.subprocess, "run") as run:
            pending = zmlib.create_pending("local_service", env="dev", action_hash="plan-hash", cfg=self.cfg)
            zmlib.grant_approval(pending["id"], "user-prompt", cfg=self.cfg)
            with self.assertRaises(zmlib.ApprovalMissing):
                run_service.start_service(self.cfg, plan, "different-plan")
            run.assert_not_called()
            run.return_value.returncode = 0
            self.assertEqual(run_service.start_service(self.cfg, plan, "plan-hash"), 0)
            self.assertIn("--server.address=127.0.0.1", run.call_args.args[0])
            self.assertIsNone(zmlib.find_approval("local_service", env="dev", cfg=self.cfg))

"""Offline tests for local Herdr endpoint selection, with no running Herdr required."""
import errno
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import herdr_endpoint as ep


class HerdrEndpointTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.env = {"XDG_CONFIG_HOME": str(self.root)}
        self.calls = []

    def bind(self, name="sample", root=None):
        base = (root or self.root) / "herdr"
        if name != "default":
            base = base / "sessions" / name
        base.mkdir(parents=True, exist_ok=True)
        path = base / "herdr.sock"
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(path))
        return path

    def status(self, argv, **kw):
        self.calls.append((argv, kw))
        self.assertEqual(argv[1:], ["--session", argv[2], "status", "--json"])
        name, env = argv[2], kw["env"]
        self.assertNotIn("HERDR_SOCKET_PATH", env)
        self.assertNotIn("HERDR_SESSION", env)
        root = Path(env["XDG_CONFIG_HOME"]) / "herdr"
        if name != "default":
            root = root / "sessions" / name
        client = dict(protocol=22, session=None if name == "default" else name)
        server = dict(client, socket=str(root / "herdr.sock"), version="0.9.5", running=True,
                      status="running", compatible=True, endpoint_compatible=True)
        return subprocess.CompletedProcess(argv, 0, json.dumps(dict(client=client, server=server)))

    def test_inherited_endpoint_survives_long_home_and_herdr_env_zero(self):
        path = self.bind()
        env = dict(HOME="/" + "x" * 120, HERDR_ENV="0", HERDR_PANE_ID="w1:p1",
                   HERDR_SOCKET_PATH=str(path), HERDR_SESSION="sample")
        original = env.copy()
        result = ep.resolve_endpoint(None, env, self.status, herdr_bin="/bin/herdr")
        self.assertEqual((result.session, result.protocol, result.version), ("sample", 22, "0.9.5"))
        self.assertEqual((result.device, result.inode), (path.stat().st_dev, path.stat().st_ino))
        self.assertEqual(result.socket, str(path))
        self.assertEqual(result.prefix, ["/bin/herdr", "--session", "sample"])
        self.assertEqual(result.env["HOME"], env["HOME"])
        self.assertEqual(result.env["XDG_CONFIG_HOME"], str(self.root))
        self.assertEqual(env, original)
        self.assertEqual(len(self.calls), 1)

    def test_explicit_other_session_uses_its_own_root(self):
        other = self.bind("other")
        inherited = self.bind(root=self.root / "elsewhere")
        env = dict(self.env, HERDR_SESSION="sample", HERDR_SOCKET_PATH=str(inherited))
        self.assertEqual(ep.resolve_endpoint("other", env, self.status).socket, str(other))
        self.assertEqual(len(self.calls), 1)

    def test_overlong_inherited_path_needs_an_existing_exact_short_selector(self):
        long_path = "/" + "a" * 110 + "/herdr/sessions/sample/herdr.sock"
        env = dict(self.env, HERDR_SOCKET_PATH=long_path)
        with self.assertRaisesRegex(ep.EndpointError, "SOCKET_PATH_TOO_LONG"):
            ep.resolve_endpoint("sample", env, self.status)
        self.assertFalse(self.calls)
        short = self.bind()
        self.assertEqual(ep.resolve_endpoint("sample", env, self.status).socket, str(short))
        self.assertEqual(len(self.calls), 1)

    def test_default_requires_explicit_null_fields_not_missing_keys(self):
        self.bind("default")
        def missing(argv, **kw):
            result = self.status(argv, **kw)
            doc = json.loads(result.stdout)
            del doc["client"]["session"]
            result.stdout = json.dumps(doc)
            return result
        with self.assertRaisesRegex(ep.EndpointError, "SESSION_MISMATCH"):
            ep.resolve_endpoint("default", self.env, missing)

    def test_same_named_sockets_in_different_roots_are_ambiguous(self):
        self.bind()
        inherited = self.bind(root=self.root / "elsewhere")
        env = dict(self.env, HERDR_SOCKET_PATH=str(inherited))
        with self.assertRaisesRegex(ep.EndpointError, "AMBIGUOUS_ENDPOINT"):
            ep.resolve_endpoint("sample", env, self.status)
        self.assertFalse(self.calls)

    def test_default_null_and_session_literally_named_herdr_are_distinct(self):
        for session in ("default", "herdr"):
            with self.subTest(session=session):
                path = self.bind(session)
                env = dict(self.env, HERDR_SOCKET_PATH=str(path))
                result = ep.resolve_endpoint(None, env, self.status)
                self.assertEqual(result.session, session)
                self.assertEqual(result.socket, str(path))
                self.assertEqual(result.status["server"]["session"], None if session == "default" else session)

    def test_missing_conflicting_or_invalid_session_never_probes(self):
        path = self.bind()
        for name in (None, "", "-s", "--help", ".", "..", "a/b", "abc\n", "x" * 65):
            with self.subTest(name=name), self.assertRaises(ep.EndpointError):
                ep.resolve_endpoint(name, self.env, self.status)
        env = dict(self.env, HERDR_SESSION="other", HERDR_SOCKET_PATH=str(path))
        with self.assertRaisesRegex(ep.EndpointError, "SESSION_SELECTOR_CHANGED"):
            ep.resolve_endpoint(None, env, self.status)
        self.assertFalse(self.calls)

    def test_no_server_or_nonstandard_inherited_path_never_starts_herdr(self):
        for invalid in ("", "relative/path", "/custom.sock", "/herdr.sock", "/x/../herdr/herdr.sock",
                        "/x/herdr/sessions/default/herdr.sock", "/x/\0/herdr/herdr.sock"):
            with self.subTest(path=invalid), self.assertRaises(ep.EndpointError):
                ep.resolve_endpoint("sample", dict(self.env, HERDR_SOCKET_PATH=invalid), self.status)
        self.assertFalse(self.calls)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_103_vs_104_bytes_including_multibyte_paths(self):
        for prefix in ("x", "样本"):
            for size in (103, 104):
                with self.subTest(prefix=prefix, size=size):
                    pad = size - len(os.fsencode(self.root / prefix / "herdr" / "herdr.sock"))
                    root = self.root / (prefix + "z" * pad)
                    env = {"XDG_CONFIG_HOME": str(root)}
                    self.calls.clear()
                    if size == 103:
                        path = self.bind("default", root)
                        self.assertEqual(len(os.fsencode(path)), 103)
                        self.assertEqual(ep.resolve_endpoint("default", env, self.status).socket, str(path))
                    else:
                        with self.assertRaisesRegex(ep.EndpointError, "SOCKET_PATH_TOO_LONG"):
                            ep.resolve_endpoint("default", env, self.status)
                        self.assertFalse(self.calls)

    def test_symlink_parent_symlink_file_and_wrong_owner_refused(self):
        path = self.bind()
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ep.EndpointError, "UNVERIFIED_SOCKET"):
            ep.resolve_endpoint("sample", {"XDG_CONFIG_HOME": str(alias)}, self.status)
        with patch.object(ep.os, "getuid", return_value=path.stat().st_uid + 1):
            with self.assertRaisesRegex(ep.EndpointError, "UNVERIFIED_SOCKET"):
                ep.resolve_endpoint("sample", self.env, self.status)
        replacement = path.with_name("old")
        path.rename(replacement)
        path.symlink_to(replacement)
        with self.assertRaisesRegex(ep.EndpointError, "UNVERIFIED_SOCKET"):
            ep.resolve_endpoint("sample", self.env, self.status)
        path.unlink()
        path.touch()
        with self.assertRaisesRegex(ep.EndpointError, "UNVERIFIED_SOCKET"):
            ep.resolve_endpoint("sample", self.env, self.status)
        self.assertFalse(self.calls)

    def test_socket_replaced_during_or_after_status_is_rejected(self):
        path = self.bind()
        def rotate(argv, **kw):
            path.rename(path.with_name("old"))
            self.bind()
            return self.status(argv, **kw)
        with self.assertRaisesRegex(ep.EndpointError, "SERVER_CHANGED"):
            ep.resolve_endpoint("sample", self.env, rotate)
        result = ep.resolve_endpoint("sample", self.env, self.status)
        path.rename(path.with_name("again"))
        self.bind()
        with self.assertRaisesRegex(ep.EndpointError, "SERVER_CHANGED"):
            result.verify()

    def test_status_requires_consistent_identity_and_strict_protocol_types(self):
        self.bind()
        for section, field, value in (("client", "session", "other"), ("server", "session", None),
                                      ("server", "socket", "/same/name/herdr.sock"),
                                      ("client", "protocol", 23), ("server", "protocol", True),
                                      ("server", "running", 1), ("server", "status", "stopped"),
                                      ("server", "compatible", "true"), ("server", "endpoint_compatible", False)):
            def mismatch(argv, **kw):
                result = self.status(argv, **kw)
                doc = json.loads(result.stdout)
                doc[section][field] = value
                result.stdout = json.dumps(doc)
                return result
            with self.subTest(field=field, value=value), self.assertRaises(ep.EndpointError):
                ep.resolve_endpoint("sample", self.env, mismatch)

    def test_deadline_error_invalid_json_and_response_limits(self):
        self.bind()
        with self.assertRaisesRegex(ep.EndpointError, "TIMEOUT"):
            ep.resolve_endpoint("sample", self.env, self.status, deadline=time.monotonic() - 1)
        self.assertFalse(self.calls)
        for rc, data, code in [(1, b"", "SOURCE_UNAVAILABLE"), (0, b"\xff", "INVALID_STATUS"),
                               (0, "[]", "INVALID_STATUS"), (0, '{"a":1,"a":2}', "INVALID_STATUS"),
                               (0, "x" * (ep.JSON_LIMIT + 1), "LIMIT_EXCEEDED")]:
            runner = Mock(return_value=subprocess.CompletedProcess([], rc, data))
            with self.subTest(code=code), self.assertRaisesRegex(ep.EndpointError, code):
                ep.resolve_endpoint("sample", self.env, runner)
        with patch.object(ep, "read_bounded", side_effect=subprocess.TimeoutExpired("herdr", 1)):
            with self.assertRaisesRegex(ep.EndpointError, "TIMEOUT"):
                ep.resolve_endpoint("sample", self.env)

    def test_pipe_reader_honors_byte_limit_and_child_env(self):
        argv = [sys.executable, "-IB", "-c", "import os; print(os.environ['SAMPLE'])"]
        kwargs = dict(deadline=time.monotonic() + 8, limit=5, env=dict(os.environ, SAMPLE="test"))
        self.assertEqual(ep.read_bounded(argv, **kwargs), b"test\n")
        with self.assertRaisesRegex(ep.EndpointError, "LIMIT_EXCEEDED"):
            ep.read_bounded(argv, **dict(kwargs, limit=4))

    def test_socket_permission_failure_never_uses_a_second_root(self):
        env = dict(self.env, HERDR_SOCKET_PATH="/blocked/herdr/sessions/sample/herdr.sock")
        for code in (errno.EPERM, errno.EACCES):
            with self.subTest(code=code), patch.object(ep.os, "lstat", side_effect=OSError(code, "private")) as lookup:
                with self.assertRaisesRegex(ep.EndpointError, "^CALLER_ACCESS_DENIED$"):
                    ep.resolve_endpoint("sample", env, self.status)
                lookup.assert_called_once_with(env["HERDR_SOCKET_PATH"])
        self.assertFalse(self.calls)

    def test_status_os_errors_report_specific_causes(self):
        self.bind()
        for error, expected in ((errno.EPERM, "CALLER_ACCESS_DENIED"), (errno.EACCES, "CALLER_ACCESS_DENIED"),
                                (errno.ECONNREFUSED, "CONNECTION_REFUSED"), (errno.ETIMEDOUT, "TIMEOUT"),
                                (errno.ENOENT, "SOURCE_UNAVAILABLE")):
            runner = Mock(side_effect=OSError(error, "private"))
            with self.subTest(error=error), self.assertRaises(ep.EndpointError) as caught:
                ep.resolve_endpoint("sample", self.env, runner)
            self.assertEqual(str(caught.exception), expected)
            runner.assert_called_once()

    def test_classify_only_failed_stderr_and_do_not_echo_it(self):
        self.bind()
        samples = {
            "CALLER_ACCESS_DENIED": [b"EPERM", "EACCES", "PermissionDenied", "Permission denied",
                                     "Operation not permitted", "[Errno 13]", "(os error 1)"],
            "SOCKET_MISSING": ["No such file or directory"],
            "CONNECTION_REFUSED": ["Connection refused"],
            "SERVER_NOT_RUNNING": ["SERVER_NOT_RUNNING"],
            "TIMEOUT": ["connection timed out"],
            "SOURCE_UNAVAILABLE": ["[Errno 130] (os error 111)", "unrecognized response"],
        }
        for expected, messages in samples.items():
            for message in messages:
                runner = Mock(return_value=subprocess.CompletedProcess([], 1, "private EPERM", message))
                with self.subTest(message=message), self.assertRaises(ep.EndpointError) as caught:
                    ep.resolve_endpoint("sample", self.env, runner)
                self.assertEqual(str(caught.exception), expected)
                runner.assert_called_once()

    def test_reader_drains_both_pipes_and_hides_diagnostics(self):
        child = ("import os; os.write(2, b'private Operation not permitted: ' + b'x' * 262144); "
                 "os.write(1, b'y' * 262144); os.write(2, b'z' * 262144)")
        argv = [sys.executable, "-IB", "-c", child]
        kwargs = dict(deadline=time.monotonic() + 10, limit=262144)
        self.assertEqual(ep.read_bounded(argv, **kwargs), b"y" * 262144)
        argv[-1] += "; raise SystemExit(1)"
        with patch.object(ep, "failure_code", wraps=ep.failure_code) as classify:
            with self.assertRaisesRegex(ep.EndpointError, "^CALLER_ACCESS_DENIED$"):
                ep.read_bounded(argv, **kwargs)
            self.assertEqual(len(classify.call_args.args[0]), ep.STDERR_CLASSIFY_LIMIT)

    def test_bounded_reader_permission_and_deadline(self):
        with patch.object(subprocess, "Popen", side_effect=PermissionError(errno.EPERM, "private")):
            with self.assertRaisesRegex(ep.EndpointError, "^CALLER_ACCESS_DENIED$"):
                ep.read_bounded(["herdr"], deadline=time.monotonic() + 5, limit=32)
        argv = [sys.executable, "-IB", "-c", "import os, time; os.close(1); time.sleep(5)"]
        with self.assertRaises(subprocess.TimeoutExpired):
            ep.read_bounded(argv, deadline=time.monotonic() + 0.1, limit=32)


if __name__ == "__main__":
    unittest.main()

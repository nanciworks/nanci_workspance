import unittest

from ssproxy.__main__ import build_parser, resolve_password


class CliTests(unittest.TestCase):
    def test_parser_uses_safe_local_defaults(self):
        args = build_parser().parse_args(["--server", "ss.example.test"])

        self.assertEqual(args.server, "ss.example.test")
        self.assertEqual(args.server_port, 8388)
        self.assertEqual(args.local_host, "127.0.0.1")
        self.assertEqual(args.local_port, 1080)
        self.assertEqual(args.method, "aes-256-cfb")

    def test_reads_password_from_named_environment_variable(self):
        prompted = False

        def prompt(_message):
            nonlocal prompted
            prompted = True
            return "prompt-password"

        password = resolve_password(
            "MY_SS_PASSWORD",
            {"MY_SS_PASSWORD": "environment-password"},
            prompt,
        )

        self.assertEqual(password, "environment-password")
        self.assertFalse(prompted)

    def test_prompts_when_environment_variable_is_missing(self):
        password = resolve_password(
            "SS_PASSWORD",
            {},
            lambda message: "prompt-password",
        )

        self.assertEqual(password, "prompt-password")

    def test_rejects_empty_password(self):
        with self.assertRaisesRegex(ValueError, "password must not be empty"):
            resolve_password("SS_PASSWORD", {}, lambda message: "")


if __name__ == "__main__":
    unittest.main()

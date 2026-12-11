import smtplib
import unittest
from unittest.mock import Mock, patch

from wacrm_mail import main, send_or_check


class GmailTests(unittest.TestCase):
    @patch("wacrm_mail.smtplib.SMTP_SSL")
    def test_ready_alert_uses_tls_and_contains_instance_details(self, ssl_client):
        smtp = ssl_client.return_value.__enter__.return_value
        send_or_check("wacrm@example.com", "app-password", {
            "public_ip": "192.0.2.2", "instance_id": "verified-instance",
        })
        self.assertEqual(ssl_client.call_args.args, ("smtp.gmail.com", 465))
        self.assertTrue(ssl_client.call_args.kwargs["context"].check_hostname)
        smtp.login.assert_called_once_with("wacrm@example.com", "app-password")
        smtp.send_message.assert_called_once()
        message = smtp.send_message.call_args.args[0]
        self.assertEqual(message["To"], "wacrm@example.com")
        self.assertIn("192.0.2.2", message.get_content())
        self.assertIn("verified-instance", message.get_content())

    @patch("wacrm_mail.smtplib.SMTP_SSL")
    def test_authentication_check_does_not_send_email(self, ssl_client):
        smtp = ssl_client.return_value.__enter__.return_value
        send_or_check("wacrm@example.com", "app-password", None)
        smtp.login.assert_called_once()
        smtp.send_message.assert_not_called()

    @patch.dict("os.environ", {
        "WACRM_SMTP_USER": "wacrm@example.com", "WACRM_SMTP_PASSWORD": "app password",
    })
    @patch("sys.argv", ["wacrm_mail.py"])
    @patch("wacrm_mail.send_or_check", Mock(side_effect=smtplib.SMTPAuthenticationError(535, b"private")))
    @patch("builtins.print")
    def test_authentication_failure_exits_nonzero_without_logging_smtp_response(self, log):
        self.assertEqual(main(), 1)
        log.assert_called_once()
        self.assertIn("Gmail rejected", log.call_args.args[0])
        self.assertNotIn("private", log.call_args.args[0])

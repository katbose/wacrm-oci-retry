"""Check Gmail SMTP credentials or send a WACRM provisioned-VM alert."""

import argparse
from email.message import EmailMessage
import json
import os
from pathlib import Path
import smtplib
import ssl


def send_or_check(user, password, ready):
    message = None
    if ready is not None:
        message = EmailMessage()
        message["From"] = user
        message["To"] = user
        message["Subject"] = "WACRM is running on Oracle Cloud"
        public_ip = ready["public_ip"] or "None reported by Oracle"
        message.set_content(
            "Oracle verified that rgss-wacrm is RUNNING for rgss-wacrm-stack.\n\n"
            "Region: Mumbai AD-1\n"
            "Shape: VM.Standard.A1.Flex, 2 OCPUs, 12 GB RAM\n"
            f"Public IP: {public_ip}\n"
            f"Instance OCID: {ready['instance_id']}\n"
        )
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15, context=ssl.create_default_context()) as smtp:
        smtp.login(user, password)
        if message is not None:
            smtp.send_message(message)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ready-file", type=Path, help="Send the alert for this verified instance.")
    args = parser.parse_args()
    user = os.environ.get("WACRM_SMTP_USER", "").strip()
    password = "".join(os.environ.get("WACRM_SMTP_PASSWORD", "").split())
    if not user or not password:
        print("::error::Set WACRM_SMTP_USER and WACRM_SMTP_PASSWORD in GitHub Actions secrets.")
        return 1
    try:
        ready = json.loads(args.ready_file.read_text(encoding="utf-8")) if args.ready_file else None
        send_or_check(user, password, ready)
    except smtplib.SMTPAuthenticationError:
        print("::error::Gmail rejected the SMTP credentials. Check the address and app password.")
        return 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"::error::The Gmail operation failed ({type(error).__name__}).")
        return 1
    print("Gmail accepted the VM alert." if args.ready_file else "Gmail SMTP authentication succeeded.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

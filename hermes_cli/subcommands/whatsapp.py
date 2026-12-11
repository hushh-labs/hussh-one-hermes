"""``hermes whatsapp`` subcommand parser."""

from __future__ import annotations

from typing import Callable


def build_whatsapp_parser(subparsers, *, cmd_whatsapp: Callable) -> None:
    """Attach the ``whatsapp`` subcommand to ``subparsers``."""
    whatsapp_parser = subparsers.add_parser(
        "whatsapp", help="Set up WhatsApp integration or import full history archives",
        description="Configure WhatsApp, pair via QR code, or import full history exports")
    whatsapp_parser.add_argument("--passkey-browser", metavar="EXECUTABLE",
                                 help="Local Chrome/Edge executable for interactive passkey verification")
    whatsapp_parser.set_defaults(func=cmd_whatsapp, whatsapp_action=None)

    wa_sub = whatsapp_parser.add_subparsers(dest="whatsapp_action")
    imp = wa_sub.add_parser(
        "import",
        help="Import full WhatsApp history from Android msgstore.db(.crypt15), chat exports (.zip/.txt), or a drop folder",
        description=(
            "Merge full Day-1 WhatsApp history into the local profile archive without overwriting existing messages. "
            "Supports Android E2EE msgstore.db.crypt15 (prompts securely for your 64-digit backup key), "
            "decrypted msgstore.db, WhatsApp chat export .zip/.txt files, or a directory of exports."
        ),
    )
    imp.add_argument(
        "path",
        nargs="?",
        default="",
        help="Path to msgstore.db.crypt15, msgstore.db, chat export (.zip/.txt), or folder (default: profile whatsapp/imports)",
    )
    imp.add_argument("--key-file", metavar="FILE", default="",
                     help="Path to a file containing the 64-digit hex key or Android encrypted_backup.key")
    imp.add_argument("--wa-db", metavar="FILE", default="",
                     help="Optional Android wa.db (or wa.db.crypt15) for contact display names")
    imp.add_argument("--chat-name", metavar="NAME", default="",
                     help="Target chat or group name for single-chat .txt/.zip exports (inferred from filename if omitted)")
    imp.add_argument("--chat-id", metavar="JID", default="",
                     help="Optional exact WhatsApp JID for single-chat .txt/.zip exports")
    imp.add_argument("--owner-name", metavar="NAME", default="",
                     help="Owner display name as it appears in exported .txt chats")
    imp.add_argument("--merge-db", action="store_true",
                     help="Treat path as another Hermes history.db and merge it non-destructively")
    imp.add_argument("--keep-files", action="store_true",
                     help="When importing a folder, leave processed files in place instead of moving them to processed/")
    imp.set_defaults(func=cmd_whatsapp, whatsapp_action="import")


def build_whatsapp_cloud_parser(subparsers, *, cmd_whatsapp_cloud: Callable) -> None:
    """Attach the ``whatsapp-cloud`` subcommand (official Meta Cloud API)."""
    whatsapp_cloud_parser = subparsers.add_parser(
        "whatsapp-cloud", help="Set up WhatsApp Business Cloud API integration",
        description="Configure the official Meta WhatsApp Business Cloud API "
            "adapter (Business account required, public webhook URL "
            "required). Distinct from `hermes whatsapp` which sets up "
            "the Baileys bridge for personal accounts.")
    whatsapp_cloud_parser.set_defaults(func=cmd_whatsapp_cloud)

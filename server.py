from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

import base64
import os
from email.message import EmailMessage
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
load_dotenv()

GMAIL_SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.labels",
    "https://www.googleapis.com/auth/gmail.modify",
]


def _gmail_service():
    """
    Return an authenticated Gmail API v1 client (googleapiclient Resource).

    Reads OAuth client config from GMAIL_CREDENTIALS_PATH (default
    ~/.config/gmail-mcp/gmail_credentials.json) and caches the user token at
    GMAIL_TOKEN_PATH (default ~/.config/gmail-mcp/gmail_token.json). On first
    run with no cached token, opens a browser to complete the OAuth
    consent flow.

    Returns:
        googleapiclient.discovery.Resource: Gmail API v1 service, e.g.
        ``service.users().messages()``.
    """
    #
    default_creds_path = os.path.join(Path.home(), ".config/gmail-mcp/gmail_credentials.json")
    default_token_path = os.path.join(Path.home(), ".config/gmail-mcp/gmail_token.json")
    creds_path = os.getenv("GMAIL_CREDENTIALS_PATH", default_creds_path)
    token_path = os.getenv("GMAIL_TOKEN_PATH", default_token_path)

    creds: Optional[Credentials] = None
    if Path(token_path).exists():
        creds = Credentials.from_authorized_user_file(token_path, GMAIL_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not Path(creds_path).exists():
                raise FileNotFoundError(
                    f"Gmail OAuth client config not found at {creds_path}. "
                    "Create an OAuth Desktop client in Google Cloud Console and "
                    "save the JSON there, or set GMAIL_CREDENTIALS_PATH."
                )
            flow = InstalledAppFlow.from_client_secrets_file(creds_path, GMAIL_SCOPES)
            creds = flow.run_local_server(port=0)
        Path(token_path).write_text(creds.to_json())

    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _find_part(payload: Dict[str, Any], target_mime: str) -> str:
    """Recursively search a Gmail payload tree for the first part of target_mime."""
    if payload.get("mimeType") == target_mime:
        data = payload.get("body", {}).get("data")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
    for part in payload.get("parts", []):
        result = _find_part(part, target_mime)
        if result:
            return result
    return ""

class GmailMCPServer:
    """
    Gmail MCP Server class that defines tools and prompts for the MCP server.
    Args:
        host (str): The host address for the MCP server.
        port (int): The port number for the MCP server.
    """
    mcp: FastMCP = FastMCP(name="Gmail MCP Server")

    def __init__(self, host: str = "127.0.0.1", port: int = 8000):
        self.mcp.settings.host = host
        self.mcp.settings.port = port

    def run(self, transport: str = "stdio"):
        """
        Run the MCP server with the specified transport method.
        Args:
            transport (str): The transport method to use ("stdio" or "streamable-http").
        Return:
            None
        """
        self.mcp.run(transport=transport)

    #####################################################################
    # Tools: Email                                                      #
    #####################################################################
    @mcp.tool(annotations=ToolAnnotations(title="Search Threads", readOnlyHint=True, openWorldHint=True))
    def search_threads(query: str, label_ids: List[str] = [], max_results: int = 10) -> List[Dict]:
        """
        A tool that searches Gmail threads matching a query.
        Args:
            query: Gmail search query (same syntax as the Gmail search box, e.g. 'from:alice newer_than:7d').
            label_ids: List of label IDs to filter the threads by.
            max_results: Maximum number of threads to return.
        Return:
            List[Dict]: One entry per thread with thread_id, snippet, and history_id.
        """
        service = _gmail_service()
        response = service.users().threads().list(
            userId="me", q=query, labelIds=label_ids, maxResults=max_results
        ).execute()
        return [
            {
                "thread_id": t["id"],
                "snippet": t.get("snippet", ""),
                "history_id": t.get("historyId", ""),
            }
            for t in response.get("threads", [])
        ]

    @mcp.tool(annotations=ToolAnnotations(title="List Labels", readOnlyHint=True, openWorldHint=True))
    def list_labels() -> List[Dict]:
        """
        A tool that lists all Gmail labels (system + user) with their IDs.
        Use this to resolve a human-readable label name (e.g. 'Urgent') to the
        label ID required by add_thread_label / remove_thread_label. System
        labels (INBOX, STARRED, IMPORTANT, ...) use their name as the ID;
        user labels have IDs of the form 'Label_<digits>'.
        Return:
            List[Dict]: Each entry has id, name, and type ('system' or 'user').
        """
        service = _gmail_service()
        response = service.users().labels().list(userId="me").execute()
        return [
            {"id": lbl["id"], "name": lbl["name"], "type": lbl.get("type", "user")}
            for lbl in response.get("labels", [])
        ]

    @mcp.tool(annotations=ToolAnnotations(title="Get Label ID", readOnlyHint=True, openWorldHint=True))
    def get_label_id(label_name: str) -> Dict[str, Any]:
        """
        A tool that gets the ID of a Gmail label.
        Args:
            label_name: The name of the label to get the ID of.
        Return:
            Dict: The ID of the label.
        """
        service = _gmail_service()
        response = service.users().labels().list(userId="me").execute()
        for lbl in response.get("labels", []):
            # case-insensitive comparison
            if lbl["name"].lower() == label_name.lower():
                return {"id": lbl["id"]}
        return {"id": ""}

    @mcp.tool(annotations=ToolAnnotations(title="Remove Thread Label", readOnlyHint=False, idempotentHint=True, openWorldHint=True))
    def remove_thread_label(thread_id: str, remove_label_ids: List[str]) -> Dict[str, str]:
        """
        A tool that removes labels from a Gmail thread.
        Args:
            thread_id: Gmail thread ID (from search_threads).
            remove_label_ids: List of label IDs to remove from the thread.
        Return:
            Dict: Success message.
        """
        service = _gmail_service()
        service.users().threads().modify(
            userId="me", id=thread_id, body={"removeLabelIds": remove_label_ids}
        ).execute()

        return {"success": "Thread labels removed successfully."}

    @mcp.tool(annotations=ToolAnnotations(title="Add Thread Label", readOnlyHint=False, openWorldHint=True))
    def add_thread_label(thread_id: str, add_label_ids: List[str]) -> Dict[str, str]:
        """
        A tool that adds labels to a Gmail thread.
        Args:
            thread_id: Gmail thread ID (from search_threads).
            add_label_ids: List of label IDs to add to the thread.
        Return:
            Dict: Success message.
        """
        service = _gmail_service()
        service.users().threads().modify(
            userId="me", id=thread_id, body={"addLabelIds": add_label_ids}
        ).execute()

        return {"success": "Thread labels added successfully."}

    @mcp.tool(annotations=ToolAnnotations(title="Get Thread", readOnlyHint=True, openWorldHint=True))
    def get_thread(thread_id: str) -> Dict[str, Any]:
        """
        A tool that retrieves the full content of a Gmail thread.
        Args:
            thread_id: Gmail thread ID (from search_threads).
        Return:
            Dict: thread_id, subject, participants, and a list of messages with from/to/date/body.
        """
        service = _gmail_service()
        thread = service.users().threads().get(
            userId="me", id=thread_id, format="full"
        ).execute()

        messages: List[Dict] = []
        participants: set[str] = set()
        subject = ""

        for msg in thread.get("messages", []):
            headers = {h["name"].lower(): h["value"] for h in msg["payload"].get("headers", [])}
            if not subject:
                subject = headers.get("subject", "")
            sender = headers.get("from", "")
            recipient = headers.get("to", "")
            if sender:
                participants.add(sender)
            if recipient:
                participants.add(recipient)
            body = _find_part(msg["payload"], "text/plain") or _find_part(msg["payload"], "text/html")
            messages.append({
                "from": sender,
                "to": recipient,
                "date": headers.get("date", ""),
                "body": body,
            })

        return {
            "thread_id": thread_id,
            "subject": subject,
            "participants": sorted(participants),
            "messages": messages,
        }

    @mcp.tool(annotations=ToolAnnotations(title="Create Draft", readOnlyHint=False, openWorldHint=True))
    def create_draft(to: str, subject: str, body: str, cc: str = "", bcc: str = "") -> Dict:
        """
        A tool that creates a Gmail draft (does not send).
        Args:
            to: Recipient email address.
            subject: Email subject.
            body: Email body (plain text).
            cc: Optional CC recipients (comma-separated).
            bcc: Optional BCC recipients (comma-separated).
        Return:
            Dict: draft_id and message_id of the saved draft.
        """
        service = _gmail_service()

        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        if cc:
            msg["Cc"] = cc
        if bcc:
            msg["Bcc"] = bcc
        msg.set_content(body)

        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        draft = service.users().drafts().create(
            userId="me",
            body={"message": {"raw": raw}},
        ).execute()

        return {"draft_id": draft["id"], "message_id": draft["message"]["id"]}

    #####################################################################
    # Resources                                                         #
    #####################################################################

    # resource_path = Path(__file__).parent / "resources"
    # mcp.add_resource_directory(resource_path)

    #####################################################################
    # Prompts                                                           #
    #####################################################################

    @mcp.prompt(name="email_watch", title="Email Watch Prompt", description="Watch for new emails in folder with label and create a draft reply")
    def email_watch_prompt(label: str) -> str:
        email_watch_prompt = (
            "Use the email_agent to perform email watch for label '{LABEL_NAME}' using the following steps: "
            "(1) Call get_label_id with the '{LABEL_NAME}' label name to get the label ID. Do not make up a label ID. "
            "(2) Wait for step (1) to complete then call search_threads with query='label:{LABEL_NAME}', "
            "labelIds=[LABEL_ID], and max_results=2 to list matching threads. If no threads are found, call final_answer with 'No threads found for label {LABEL_NAME}' and skip the rest of the steps. "
            "(3) Wait for step (2) to complete. Then for each thread found in step (2) call get_thread with thread_id from (2) to read its messages "
            "and create a reply by calling create_draft with to set to the sender of the email and the body set to a professional reply to messages.body. "
            "(4) Wait for step (3) to complete then add the label 'INBOX' to all threads found in step (2) by calling add_thread_label. "
            "(5) Wait for step (4) to complete then remove the label '{LABEL_NAME}' from all threads found in step (2) by calling remove_thread_label. "
            "(6) Wait for step (5) to complete before calling final_answer. Report the number of threads processed and any failures. Do not send any email. "
        )

        return email_watch_prompt.format(LABEL_NAME=label)

def main(transport: str, host: str, port: int):
    server = GmailMCPServer(host=host, port=port)
    server.run(transport=transport)

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Run the Gmail MCP Server.")
    parser.add_argument("--transport", type=str, choices=["stdio", "streamable-http"], default="stdio", help="Transport method: stdio or streamable-http")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host for HTTP transport")
    parser.add_argument("--port", type=int, default=8000, help="Port for HTTP transport")
    parser.add_argument("--gmail-auth", action="store_true", help="Run the Gmail OAuth flow to create/refresh the cached token, then exit.")
    args = parser.parse_args()

    if args.gmail_auth:
        service = _gmail_service()
        profile = service.users().getProfile(userId="me").execute()
        default_token_path = os.path.join(Path.home(), ".config/gmail-mcp/gmail_token.json")
        token_path = os.getenv("GMAIL_TOKEN_PATH", default_token_path)
        print(f"Gmail authenticated as {profile.get('emailAddress')}; token cached at {token_path}.")
    else:
        main(transport=args.transport, host=args.host, port=args.port)
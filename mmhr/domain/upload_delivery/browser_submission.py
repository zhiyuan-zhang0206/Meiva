"""Bind the browser inbox body to the agent's quote and attachment contracts."""

from base.api_contracts.conversation.inbox.quote import HostChatQuote
from base.api_contracts.host.transport.web.submissions import BrowserInboxBody

from .host_attachments import AttachmentIds


class InboxSubmission(BrowserInboxBody[HostChatQuote, AttachmentIds]):
    """The browser inbox body specialized with the agent submission types."""

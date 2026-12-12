# meiva:link base/cluster/docs/peer-contract.md

from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from base.agents.inbox.owner_write import (
    AgentFrozenError,
    NotCurrentOwnerError,
    StaleOwnerRouteError,
    UnprovenFutureRouteError,
)
from base.agents.to_user.delivery.read_state import ReadStateOperationConflictError
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.cluster.authority.peer_contract.user_origin import UserOriginRequest
from base.cluster.authority.peer_contract.wire import decode_publication_read_ack
from base.daemon.http_transport import RouteHandler
from gateway.agents.to_user.node_read_delivery import (
    PublicationReadPeerReply,
    accept_publication_read_delivery,
)
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalWrites

PUBLICATION_READ_PEER_PATH = "/owner-local/publication-read-state"


class _PeerPacket(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    payload: str
    signature: str
    body: str

    @classmethod
    def from_bytes(cls, payload: bytes, signature: bytes, body: bytes) -> "_PeerPacket":
        return cls(
            payload=b64encode(payload).decode("ascii"),
            signature=b64encode(signature).decode("ascii"),
            body=b64encode(body).decode("ascii"),
        )

    def decode(self) -> tuple[bytes, bytes, bytes]:
        try:
            return (
                b64decode(self.payload, validate=True),
                b64decode(self.signature, validate=True),
                b64decode(self.body, validate=True),
            )
        except (Base64Error, ValueError) as exc:
            raise PeerContractError("invalid publication read peer packet") from exc


@dataclass(frozen=True, slots=True)
class PublicationReadPeerExchange:
    client: httpx.AsyncClient
    endpoint_for: Callable[[str], httpx.URL]
    max_reply_bytes: int

    def __post_init__(self) -> None:
        if self.max_reply_bytes < 1:
            raise ValueError("publication read peer reply limit must be positive")

    async def __call__(self, request: UserOriginRequest, body: bytes) -> PublicationReadPeerReply:
        endpoint = self.endpoint_for(request.audience_node)
        if endpoint.scheme not in {"http", "https"} or not endpoint.host or endpoint.userinfo:
            raise PeerContractError("invalid publication read peer endpoint")
        url = endpoint.copy_with(path=PUBLICATION_READ_PEER_PATH, query=None, fragment=None)
        packet = _PeerPacket.from_bytes(request.signing_bytes(), request.signature, body)
        try:
            async with self.client.stream(
                "POST",
                url,
                content=packet.model_dump_json(),
                headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise ConnectionError("publication read peer did not acknowledge the command")
                raw = bytearray()
                async for part in response.aiter_raw(chunk_size=self.max_reply_bytes):
                    if len(raw) + len(part) > self.max_reply_bytes:
                        raise PeerContractError("publication read peer reply exceeds the limit")
                    raw.extend(part)
        except httpx.RequestError as exc:
            raise ConnectionError("publication read peer exchange failed") from exc
        try:
            payload, signature, result = _PeerPacket.model_validate_json(raw).decode()
        except ValidationError as exc:
            raise PeerContractError("invalid publication read peer reply") from exc
        return PublicationReadPeerReply(decode_publication_read_ack(payload, signature), result)


def publication_read_peer_route(
    writes: OwnerLocalWrites, signer: Callable[[bytes], bytes]
) -> RouteHandler:
    async def receive(raw: bytes) -> tuple[int, bytes, str]:
        try:
            payload, signature, body = _PeerPacket.model_validate_json(raw).decode()
            reply = await accept_publication_read_delivery(
                writes, request_payload=payload, signature=signature, body=body, signer=signer
            )
        except ReadStateOperationConflictError:
            return 409, b'{"error":"publication read operation key conflict"}', "application/json"
        except (ValidationError, PeerContractError):
            return 422, b'{"error":"publication read request refused"}', "application/json"
        except (
            AgentFrozenError,
            NotCurrentOwnerError,
            StaleOwnerRouteError,
            UnprovenFutureRouteError,
        ):
            return 503, b'{"error":"publication read owner unavailable"}', "application/json"
        packet = _PeerPacket.from_bytes(
            reply.ack.signing_bytes(), reply.ack.signature, reply.result
        )
        return 200, packet.model_dump_json().encode(), "application/json"

    return receive

import type { components } from "./types-generated";

type Schemas = components["schemas"];

export type UserMessage = Schemas["UserMessage"];
export type UserMessageFeed = Schemas["UserMessageFeed"];
export type MarkUserMessagesSeen = Schemas["MarkSeen"];
export type UserMessagesSeen = Schemas["SeenResult"];

export type ManualUnreadCommand = Schemas["MarkPublicationUnread"] | Schemas["ClearPublicationUnread"];
export type PublicationReadCommand = Schemas["AdvancePublicationSeen"] | ManualUnreadCommand;
export type PublicationReadOutcome = Schemas["PublicationReadResult"] | Schemas["PublicationReadQueued"];

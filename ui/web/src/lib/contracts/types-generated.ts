export type paths = Record<string, never>;
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
        ActiveSchedule: {
            id: number | null;
            external_id: string | null;
            source: "platform" | "harness";
            name: string;
            status: "scheduled" | "running" | "paused" | "error";
            last_error?: string | null;
            trigger_kind: ("at" | "cron" | "every") | null;
            cron_expr: string | null;
            interval_seconds: number | null;
            run_at: string | null;
            timezone: string | null;
            next_launch_at?: string | null;
            expires_at?: string | null;
        };
        AdvanceChatSeen: {
            action: "advance_chat_seen";
            up_to_seq: string;
        };
        AgentAlias: number;
        AgentCost: {
            cost_usd: number;
            cost_usd_api: number;
            cost_usd_subscription: number;
            unpriced_calls: number;
            unpriced_calls_api: number;
            unpriced_calls_subscription: number;
            llm_calls: number;
            incomplete_usage_reports: number;
            tokens_in: number;
            tokens_out: number;
            tokens_cached: number;
            tokens_reasoning: number;
            cache_hit_pct: number | null;
        };
        AgentInspectStatistics: {
            agent_id: number;
            window_hours?: components["schemas"]["StatsWindowHours"] | null;
            applied_window_hours?: number | null;
            cost: components["schemas"]["AgentCost"];
        };
        AgentLivenessState: "working" | "active" | "idle" | "unavailable";
        AgentRoster: {
            agents: components["schemas"]["LiveRosterAgent"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        AgentStepsSnapshot: {
            goal: string | null;
            steps: components["schemas"]["StepItem"][];
            updated_at: string | null;
            max_visible_items: number;
        } & unknown;
        AnswerQuestions: {
            expected_ids: number[];
            results: components["schemas"]["QuestionResult"][];
        };
        AppliedAt: {
            node: string;
            seq: number;
        };
        AttachedSendReceipt: {
            agent: string;
            operation_key: string;
            digest: string;
            inbox_id: components["schemas"]["InboxId"];
            inbox_operation_id: string;
            inserted: boolean;
            attachment_payload: string;
        };
        AttachmentDiscarded: {
            discarded: true;
        };
        AttachmentId: string;
        AttachmentIds: components["schemas"]["AttachmentId"][];
        AttachmentInfo: {
            id: components["schemas"]["AttachmentId"];
            name: string;
            size: number;
            content_type: string;
        };
        AttachmentStaged: {
            received: number;
        };
        AttachmentWindow: {
            id: components["schemas"]["AttachmentId"];
            name: string;
            size: number;
            content_type: string;
            data: string;
            next_offset: number | null;
        };
        AttentionFocusIn: {
            client_id: string;
            agent_uuid: string | null;
        };
        AuthAck: {
            ok: true;
        };
        AuthCheck: {
            authenticated: boolean;
        };
        BrowserError: {
            error?: string | null;
            code?: string | null;
            retryable?: boolean | null;
        };
        CancelTurnReceipt: {
            agent: string;
            turn_id: components["schemas"]["LiveTurnID"];
            cancel_requested: boolean;
        };
        ChatViewReceipt: {
            agent: string;
            chat_view: components["schemas"]["ChatViewState"];
            applied?: components["schemas"]["AppliedAt"] | null;
        };
        ChatViewState: {
            hidden: boolean;
            unread: boolean;
            seen_seq: string;
            manual_unread_revision: string | null;
            has_open_question: boolean;
        };
        ChatViewWrite: components["schemas"]["SetChatVisibility"] | components["schemas"]["AdvanceChatSeen"] | components["schemas"]["MarkChatUnread"] | components["schemas"]["ClearChatUnread"];
        ChoiceQuestion: {
            note_suggestion?: string | null;
            type: "multi_select" | "single_select";
            options: components["schemas"]["QuestionOption"][];
            allow_other: false;
        };
        ClearChatUnread: {
            action: "clear_chat_unread";
            observed_revision: string;
        };
        CommandItem: {
            name: string;
            description: string;
            instruction_hint: string;
        };
        CommandsResponse: {
            commands: components["schemas"]["CommandItem"][];
        };
        CompactQueuedReceipt: {
            kind: "compact_queued";
            agent: string;
            operation_key: string;
        };
        CreateAgentHarness: components["schemas"]["Harness"];
        CreateAgentHarnessOption: {
            harness: components["schemas"]["CreateAgentHarness"];
            launchable: boolean;
            reason?: string | null;
            models: components["schemas"]["CreateAgentModelOption"][];
        };
        CreateAgentMachineRow: {
            node: string;
            local: boolean;
            state: "responding" | "unavailable";
            harnesses: components["schemas"]["CreateAgentHarnessOption"][];
            error?: string | null;
        };
        CreateAgentModelOption: {
            id: string;
            reasoning_effort_options: string[];
            reasoning_effort_default?: string | null;
            missing_credential?: string | null;
        };
        CreateAgentOptionsSnapshot: {
            machines: components["schemas"]["CreateAgentMachineRow"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        CreateAgentResult: {
            agent: string;
            alias: components["schemas"]["AgentAlias"] | null;
            node: string;
            harness: components["schemas"]["CreateAgentHarness"];
            model: string;
            reasoning_effort?: string | null;
            label?: string | null;
        };
        CreateAgentSubmission: {
            machine: string;
            harness: components["schemas"]["CreateAgentHarness"];
            model: string;
            reasoning_effort?: string | null;
            label: components["schemas"]["LabelText"];
        };
        FileChangedFrame: {
            type: "file_changed";
            watch: number;
        };
        FileRoot: {
            kind: "workspace" | "home" | "machine";
            path: string;
            agent_id: number | null;
        };
        ForkResult: {
            agent: string;
            alias: string | null;
            node: string;
            harness: components["schemas"]["Harness"];
            model: string;
            reasoning_effort?: string | null;
            label?: string | null;
            fork_source_agent: string;
            status: "forked" | "scheduled";
        };
        ForkSubmission: {
            label: components["schemas"]["LabelText"];
            prompt?: string | null;
        };
        Harness: "meiva" | "claude_code" | "codex" | "antigravity";
        HarnessNoteDescriptor: {
            layer: "meta_harness" | "harness";
            harness?: components["schemas"]["Harness"] | null;
            note_type: components["schemas"]["NoteTypeKey"];
            label: components["schemas"]["NoteLabel"];
            icon: components["schemas"]["NoteIconKey"];
        };
        HostAttentionSummary: {
            switches: number;
            looks: number;
            glances: number;
            looks_without_message: number;
            focused_seconds: number;
            mean_look_seconds: number | null;
            quiet_seconds: number | null;
            messages: number;
        };
        HostChatQuote: components["schemas"]["HostMessageQuote"] | components["schemas"]["HostFileQuote"];
        HostFileQuote: {
            kind: "file";
            path: string;
            text: string;
            line_range?: string | null;
            source_item_id?: string | null;
            via?: string[] | null;
        };
        HostMessageQuote: {
            source_item_id?: string | null;
            role: "user" | "assistant";
            text: string;
        };
        HostScheduleEntry: {
            schedule_key: string;
            host: string;
            scope: components["schemas"]["HostScheduleScope"];
            scope_agent?: string | null;
            id: number;
            name: string;
            description?: string | null;
            action: "message" | "script";
            enabled: boolean;
            status: string;
            last_error?: string | null;
            created_at?: string | null;
            updated_at?: string | null;
            scope_alias?: number | null;
            created_by_agent_uuid?: string | null;
            created_by_alias?: number | null;
            trigger_kind: components["schemas"]["TriggerKind"];
            run_at?: string | null;
            cron_expr?: string | null;
            interval_seconds?: number | null;
            timezone: string;
            timeout_seconds: number;
            next_launch_at?: string | null;
        };
        HostScheduleScope: "machine" | "local_agent";
        HostScheduleScopeIssue: {
            host: string;
            scope: components["schemas"]["HostScheduleScope"];
            scope_agent?: string | null;
            agent_id?: number | null;
            reason: string;
        };
        HostScheduleTarget: {
            host: string;
            scope: components["schemas"]["HostScheduleScope"];
            id: number;
            scope_agent?: string | null;
        };
        HostSchedulesSnapshot: {
            observed_at: string;
            schedules: components["schemas"]["HostScheduleEntry"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
            unavailable_scopes: components["schemas"]["HostScheduleScopeIssue"][];
        };
        HostTurnActivity: {
            agents: number;
            started: number;
            completed: number;
            failed: number;
        };
        HostUsageWindow: 0 | 1 | 6 | 24 | 72 | 168 | 720;
        ImageDimensions: {
            width: number;
            height: number;
        };
        InboxDelivery: "steer" | "queue";
        InboxId: number;
        InboxSubmission: {
            operation_key: string;
            content: string;
            quote?: components["schemas"]["HostChatQuote"] | null;
            delivery?: components["schemas"]["InboxDelivery"] | null;
            attachment_ids?: components["schemas"]["AttachmentIds"];
        };
        ItemDeltaFrame: {
            type: "item_delta";
            item_id: string;
            base_rev: string;
            delta_seq: number;
            delta: string;
        };
        ItemUpsertFrame: {
            type: "item_upsert";
            rev: string;
            item: components["schemas"]["TimelineItemV4"];
            delta_seq?: number | null;
            replay?: true | null;
        };
        LabelResult: {
            agent: string;
            label: string | null;
            applied?: components["schemas"]["AppliedAt"] | null;
        };
        LabelSubmission: {
            label: components["schemas"]["LabelText"];
        };
        LabelText: string;
        LiveAgentParent: {
            agent: string;
            alias?: string | null;
        };
        LiveContextUsage: {
            used_tokens: number;
            window_tokens?: number | null;
        };
        LiveDescendant: {
            source: "platform" | "harness";
            agent?: string | null;
            external_id?: string | null;
            alias?: string | null;
            parent_id?: string | null;
            label?: string | null;
            status: "running" | "idling";
            harness: components["schemas"]["_RosterHarness"];
            node: string;
            model?: string | null;
            started_at?: string | null;
            last_active_at?: string | null;
            display_to_user: boolean;
            shells?: components["schemas"]["LiveShell"][] | null;
            active_schedules?: components["schemas"]["ActiveSchedule"][] | null;
            active_shells_count: number;
            active_schedules_count: number;
            working?: boolean | null;
            active?: boolean | null;
            liveness?: components["schemas"]["AgentLivenessState"] | null;
            has_live_background?: boolean | null;
            active_descendants_count?: number | null;
        };
        LiveHostModel: {
            model: components["schemas"]["_DisplayText"];
            reasoning_effort: components["schemas"]["_DisplayText"] | null;
        };
        LiveHostUsage: {
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
            scope: "live_host_usage";
            node: string;
            as_of: string;
            window_hours: components["schemas"]["HostUsageWindow"];
            recording_since: string;
            activity: components["schemas"]["HostTurnActivity"] | null;
            running: number;
            tokens?: components["schemas"]["StatsTokens"] | null;
            cost_usd?: number | null;
            subscription_cost_usd?: number | null;
            openai_cost_usd?: number | null;
            anthropic_cost_usd?: number | null;
            google_cost_usd?: number | null;
            attention?: components["schemas"]["HostAttentionSummary"] | null;
        };
        LiveNodeID: string;
        LiveOperations: {
            stop: boolean;
            attachments?: true | null;
            workspace_files?: true | null;
        };
        LiveRosterAgent: {
            agent: string;
            harness: components["schemas"]["_RosterHarness"];
            node: components["schemas"]["LiveNodeID"];
            capabilities: components["schemas"]["LiveOperations"];
            alias: string | null;
            label?: components["schemas"]["_DisplayText"] | null;
            status?: ("running" | "idling") | null;
            chat_view?: components["schemas"]["ChatViewState"] | null;
            active_schedules?: components["schemas"]["ActiveSchedule"][] | null;
            host_model?: components["schemas"]["LiveHostModel"] | null;
            context_usage?: components["schemas"]["LiveContextUsage"] | null;
            descendants?: components["schemas"]["LiveDescendant"][] | null;
            shells?: components["schemas"]["LiveShell"][] | null;
            active_shells_count: number;
            active_schedules_count: number;
            working?: boolean | null;
            active?: boolean | null;
            liveness?: components["schemas"]["AgentLivenessState"] | null;
            active_descendants_count?: number | null;
            parent?: components["schemas"]["LiveAgentParent"] | null;
            kind?: ("cluster" | "external") | null;
            last_seen_at?: string | null;
            llm_model?: components["schemas"]["_DisplayText"] | null;
            reasoning_effort?: components["schemas"]["_DisplayText"] | null;
            spawned_at?: string | null;
            moving_to?: components["schemas"]["LiveNodeID"] | null;
            nested_under?: string | null;
            fork_source_agent?: string | null;
        };
        LiveShell: {
            task_id: string;
            kind: "shell";
            source: "platform" | "harness";
            harness?: components["schemas"]["Harness"] | null;
            status: "running";
            label?: string | null;
            started_at?: string | null;
            inspectable: boolean;
            uptime_seconds?: number | null;
            shell_session_id?: number | null;
            expires_at?: string | null;
        };
        LiveSubscriptionBalances: {
            observed_at: string;
            entries: components["schemas"]["SubscriptionBalance"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        LiveTurnID: string;
        MarkChatUnread: {
            action: "mark_chat_unread";
        };
        NoteIconKey: string;
        NoteLabel: string;
        NoteTypeKey: string;
        Notification: {
            tag: string;
            kind: components["schemas"]["NotificationKind"];
            agent: string;
            alias: components["schemas"]["AgentAlias"] | null;
            subject: string;
            body: string | null;
        };
        NotificationKind: "question" | "unread";
        NotificationSnapshot: {
            notifications: components["schemas"]["Notification"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        OpenQuestionsFeed: {
            open: components["schemas"]["PendingQuestion"][];
        };
        PendingQuestion: {
            id: number;
            title: string;
            content: string | null;
            question: components["schemas"]["ChoiceQuestion"] | components["schemas"]["TextQuestion"];
            created_at: string;
        };
        QuestionAnswer: {
            option_ids?: string[];
            text?: string | null;
            comment?: string | null;
        };
        QuestionAnswerReceipt: {
            agent: string;
            operation_key: string;
            inbox_id: components["schemas"]["InboxId"];
            applied?: components["schemas"]["AppliedAt"] | null;
        };
        QuestionOption: {
            id: string;
            label: string;
            description?: string | null;
        };
        QuestionResult: {
            id: number;
            answer?: components["schemas"]["QuestionAnswer"] | null;
            reply?: string | null;
        };
        QuestionSubmission: {
            operation_key: string;
            answers: components["schemas"]["AnswerQuestions"];
        };
        QuestionsChanged: {
            code: "questions_changed";
            open: components["schemas"]["PendingQuestion"][];
        };
        QuestionsStepsFrame: {
            type: "questions_steps";
            open_question_ids: number[];
            steps_updated_at: string | null;
        };
        Quote: {
            source_agent_id: number;
            source_item_id: string;
            source_message_id?: string | null;
            source_inbound_id?: number | null;
            source_block_idx?: number | null;
            author: string;
            created_at?: string | null;
            text: string;
            source_seq?: string | null;
        };
        ResyncFrame: {
            type: "resync";
            head_seq: string;
            head_rev: string;
            reason: components["schemas"]["ResyncReason"];
        };
        ResyncReason: "cursor_ahead" | "cursor_behind" | "slow_consumer";
        RunStateFrame: {
            type: "run_state";
            active_turn_id?: string | null;
            run_status: "running" | "idle" | "unavailable";
            turn_started_at?: string | null;
            active_turn_inbox_ids?: number[] | null;
            replay_head_rev?: string | null;
            preview_turn_ids?: string[] | null;
        };
        ScheduleDeleteReply: {
            status: "deleted";
        };
        ScheduleLogsView: {
            source: string;
            lines: string[];
        };
        ScheduleRunView: {
            id: number;
            ran_at: string;
            ok: boolean | null;
            note: string | null;
            scheduled_for?: string | null;
        };
        SdkCall: {
            method: string;
            count: number;
        };
        SendReceipt: {
            agent: string;
            operation_key: string;
            digest: string;
            inbox_id: components["schemas"]["InboxId"];
            inbox_operation_id: string;
            inserted: boolean;
        };
        SetChatVisibility: {
            action: "set_chat_visibility";
            hidden: boolean;
        };
        StatsTokens: {
            input: number;
            output: number;
            cache_read: number;
            cache_hit_pct: number | null;
        };
        StatsWindowHours: 0 | 1 | 6 | 24 | 72 | 168 | 720;
        StepItem: {
            title: string;
            status: "pending" | "in_progress" | "paused" | "done" | "skipped";
            status_changed_at: string;
        };
        SubscriptionAccountID: string;
        SubscriptionBalance: {
            account: components["schemas"]["SubscriptionAccountID"];
            provider: components["schemas"]["SubscriptionProvider"];
            node: string;
            observed_at?: string | null;
            expires_at?: string | null;
            windows: components["schemas"]["SubscriptionWindow"][];
        };
        SubscriptionProvider: "codex" | "claude" | "antigravity";
        SubscriptionWindow: {
            group: "default" | "gemini" | "claude_gpt";
            name: "primary" | "secondary" | "session" | "weekly";
            remaining_percent: number;
            duration_minutes?: number | null;
            resets_at?: string | null;
        };
        TextQuestion: {
            note_suggestion?: string | null;
            type: "text";
        };
        TimelineBodyState: "available" | "unavailable" | "truncated";
        TimelineItemKind: "user_message" | "assistant_message" | "reasoning" | "tool_call" | "tool_call_output" | "system_note";
        TimelineItemMeta: {
            images?: string[] | null;
            image_dimensions?: (components["schemas"]["ImageDimensions"] | null)[] | null;
            markdown_image_dimensions?: {
                [key: string]: components["schemas"]["ImageDimensions"];
            } | null;
            image_captions?: string[] | null;
            files?: components["schemas"]["TimelineUploadFile"][] | null;
            attachments?: components["schemas"]["AttachmentInfo"][] | null;
            quote?: components["schemas"]["HostChatQuote"] | null;
            browser_send_id?: string | null;
            delivery?: components["schemas"]["InboxDelivery"] | null;
            input_origin?: string | null;
            input_sender_alias?: string | null;
            suggestions?: string[] | null;
            sdk_calls?: components["schemas"]["SdkCall"][] | null;
            reasoning_tokens?: number | null;
            tool_name?: string | null;
            tool_use_id?: string | null;
            tool_is_error?: boolean | null;
            compact_id?: string | null;
            reply_mode?: ("naive" | "prefix" | "bridge") | null;
            non_human_wake?: boolean | null;
            explicit_visibility?: boolean | null;
            harness?: components["schemas"]["Harness"] | null;
            session_id?: string | null;
            provider_turn_id?: string | null;
            checkpoint_id?: string | null;
            failure_reason?: string | null;
            failure_detail?: string | null;
            gap_key?: string | null;
            source_ref?: string | null;
        };
        TimelineItemStatus: "pending" | "streaming" | "completed" | "failed" | "interrupted";
        TimelineItemV4: {
            seq: string;
            rev: string;
            item_id: string;
            turn_id?: string | null;
            parent_item_id?: string | null;
            kind: components["schemas"]["TimelineItemKind"];
            status: components["schemas"]["TimelineItemStatus"];
            note_type?: components["schemas"]["NoteTypeKey"] | null;
            note_harness?: components["schemas"]["Harness"] | null;
            source?: string | null;
            show_timestamp: boolean;
            payload: string;
            body_state: components["schemas"]["TimelineBodyState"];
            created_at?: string | null;
            started_at?: string | null;
            ended_at?: string | null;
            inbox_id?: number | null;
            meta?: components["schemas"]["TimelineItemMeta"];
        };
        TimelinePageV4: {
            head_seq: string;
            head_rev: string;
            items: components["schemas"]["TimelineItemV4"][];
            next_before_seq?: string | null;
            next_after_seq?: string | null;
            active_turn_id?: string | null;
            run_status: "running" | "idle" | "unavailable";
            turn_started_at?: string | null;
            active_turn_inbox_ids?: number[] | null;
            server_now: string;
        };
        TimelineStreamFrame: components["schemas"]["ItemUpsertFrame"] | components["schemas"]["ItemDeltaFrame"] | components["schemas"]["ResyncFrame"] | components["schemas"]["RunStateFrame"] | components["schemas"]["QuestionsStepsFrame"] | components["schemas"]["FileChangedFrame"];
        TimelineUploadFile: {
            name: string;
            size: number;
            content_type: string;
            url: string;
            width?: number | null;
            height?: number | null;
        };
        TriggerKind: "at" | "cron" | "every";
        UnavailableHosts: string[];
        WorkspaceDirEntry: {
            name: string;
            path: string;
            kind: "dir" | "file";
            size: number | null;
            modified_at: string;
        };
        WorkspaceDirListing: {
            path: string;
            root: components["schemas"]["FileRoot"];
            parent: string | null;
            entries: components["schemas"]["WorkspaceDirEntry"][];
            truncated: boolean;
        };
        WorkspaceDocumentResponse: {
            content: string | null;
            modified_at: string | null;
        };
        WorkspaceFileResponse: {
            path: string;
            root: components["schemas"]["FileRoot"];
            name: string;
            extension: string;
            content: string;
            size: number;
            binary: boolean;
            modified_at: string;
        };
        _DisplayText: string;
        _RosterHarness: string;
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export type operations = Record<string, never>;

export type paths = Record<string, never>;
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
        Acceptance: {
            batch_id: string;
            agent_id: number;
            directory: string;
            files: components["schemas"]["Object"][];
            status_url: string;
            quote?: components["schemas"]["Quote"] | null;
        };
        ActiveDraftBlock: {
            turn_id: string;
            block_id?: string | null;
            kind: "input" | "reply" | "reasoning" | "tool_call" | "tool_result";
            delta_seq: string;
            text: string;
            started_at: string;
            ended_at: string | null;
            done: boolean;
            source?: string | null;
            inbound_id?: number | null;
            browser_send_id?: string | null;
            is_error?: boolean | null;
        };
        ActiveSchedule: {
            id: number | null;
            external_id: string | null;
            source: "platform" | "harness";
            name: string;
            status: "scheduled" | "running" | "stopped" | "error";
            trigger_kind: "at" | "cron" | "every";
            cron_expr: string | null;
            interval_seconds: number | null;
            run_at: string | null;
            timezone: string | null;
            next_launch_at: string | null;
        };
        AdvanceChatSeen: {
            action: "advance_chat_seen";
            up_to_seq: string;
        };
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
        AgentMachineRow: {
            name: string;
            description?: string | null;
            live: boolean;
            is_staging: boolean;
        };
        AgentRoster: {
            agents: components["schemas"]["LiveRosterAgent"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        AgentStatus: "running" | "idling";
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
            agent_id: number | null;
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
        };
        ChatViewState: {
            hidden: boolean;
            unread: boolean;
            seen_seq: string;
            manual_unread_revision: string | null;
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
        ClusterStatus: {
            machine_name: string;
            serve_gateway: boolean;
            serve_agent_runner: boolean;
            serve_observability_station: boolean;
            paused: boolean;
            paused_reason?: ("no_state" | "startup") | null;
            head_sha?: string | null;
            running_sha?: string | null;
            schema_mismatch?: components["schemas"]["SchemaMismatchStatus"] | null;
            shell_count: number;
            agent_host_online?: boolean | null;
            supervisor_online?: boolean | null;
            agent_count: number;
            session_count: number;
            agent_groups: {
                [key: string]: unknown;
            }[];
            resource?: components["schemas"]["ResourceSample"] | null;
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
        ConfigFieldWriteResult: {
            ok: boolean;
            reason?: string | null;
        };
        ConfigWriteResult: {
            applied: boolean;
            results: {
                [key: string]: components["schemas"]["ConfigFieldWriteResult"];
            };
            restart_required: string[];
        };
        ContextBreakdownResponse: {
            total_input_tokens: number;
            estimated: boolean;
            exact_fraction: number;
            max_input_tokens: number;
            soft_compact_tokens: number;
            hard_compact_tokens: number;
            sections: components["schemas"]["ContextSection"][];
            categories: components["schemas"]["ContextCategory"][];
        };
        ContextCategory: {
            kind: string;
            tokens: number;
            estimated: boolean;
            exact_fraction: number;
        };
        ContextSection: {
            name: string;
            tokens: number;
            estimated: boolean;
            children?: components["schemas"]["ContextSection"][];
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
        };
        CreateAgentOptionsSnapshot: {
            machines: components["schemas"]["CreateAgentMachineRow"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        CreateAgentResult: {
            agent: string;
            alias: components["schemas"]["LegacyAgentAlias"];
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
        DeliveryStatus: {
            batch_id: string;
            state: "pending" | "accepted" | "hold";
            reason: string | null;
            directory: string;
            message_text: string;
            quote?: components["schemas"]["Quote"] | null;
            files: components["schemas"]["Object"][];
            inbound_id: number | null;
            source: components["schemas"]["UnitIdentity"];
            target: components["schemas"]["UnitIdentity"];
            attempts: number;
            next_attempt_at: string | null;
        };
        FeedbackOutcome: "accepted" | "edited" | "rejected";
        FileRoot: {
            kind: "workspace" | "home" | "machine";
            path: string;
            agent_id: number | null;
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
        HostChatQuote: {
            source_item_id: string;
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
            agent_id?: number | null;
            created_by_agent_id?: number | null;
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
            reconciliation_required: number;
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
        };
        LabelResult: {
            agent: string;
            label: string | null;
        };
        LabelSubmission: {
            label: components["schemas"]["LabelText"];
        };
        LabelText: string;
        LegacyAgentAlias: number;
        LiveAgentParent: {
            agent: string;
            alias?: string | null;
        };
        LiveContextUsage: {
            used_tokens: number;
            window_tokens?: number | null;
        };
        LiveHostModel: {
            model: components["schemas"]["_DisplayText"];
            reasoning_effort: components["schemas"]["_DisplayText"] | null;
        };
        LiveHostPeerObservation: {
            node: string;
            state: components["schemas"]["LiveHostState"];
            harnesses: components["schemas"]["Harness"][];
        };
        LiveHostState: "responding" | "unavailable" | "unverified";
        LiveHostStatus: {
            node: string;
            observed_at: string;
            peers: components["schemas"]["LiveHostPeerObservation"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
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
            submit: boolean;
            stop: boolean;
            set_chat_visibility?: true | null;
            advance_chat_seen?: true | null;
            mark_chat_unread?: true | null;
            clear_chat_unread?: true | null;
            attachments?: true | null;
            workspace_files?: true | null;
            activity?: true | null;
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
            subagents?: components["schemas"]["LiveSubagent"][] | null;
            shells?: components["schemas"]["LiveShell"][] | null;
            active_shells_count: number;
            active_workers_count?: number | null;
            working?: boolean | null;
            active?: boolean | null;
            liveness?: components["schemas"]["AgentLivenessState"] | null;
            active_descendants_count?: number | null;
            active_hidden_descendants_count?: number | null;
            parent?: components["schemas"]["LiveAgentParent"] | null;
            kind?: ("cluster" | "external") | null;
            last_seen_at?: string | null;
            llm_model?: components["schemas"]["_DisplayText"] | null;
            reasoning_effort?: components["schemas"]["_DisplayText"] | null;
            spawned_at?: string | null;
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
        LiveSubagent: {
            source: "platform" | "harness";
            agent?: string | null;
            external_id?: string | null;
            alias?: string | null;
            label?: string | null;
            status: "running" | "idling";
            harness: components["schemas"]["_RosterHarness"];
            node: string;
            model?: string | null;
            started_at?: string | null;
            last_active_at?: string | null;
            display_to_user: boolean;
            active_shells_count: number;
            active_schedules_count: number;
            active_workers_count: number;
            working?: boolean | null;
            active?: boolean | null;
            liveness?: components["schemas"]["AgentLivenessState"] | null;
            has_live_schedule?: boolean | null;
            has_live_background?: boolean | null;
            active_descendants_count?: number | null;
            active_hidden_descendants_count?: number | null;
        };
        LiveSubscriptionBalances: {
            observed_at: string;
            entries: components["schemas"]["SubscriptionBalance"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        LiveTurnID: string;
        LiveUserAgent: {
            agent: string;
            harness: components["schemas"]["Harness"];
            node: components["schemas"]["LiveNodeID"];
            capabilities: components["schemas"]["LiveOperations"];
            alias?: string | null;
            label?: components["schemas"]["_DisplayText"] | null;
            status?: ("running" | "idling") | null;
            chat_view?: components["schemas"]["ChatViewState"] | null;
            active_schedules?: components["schemas"]["ActiveSchedule"][] | null;
            host_model?: components["schemas"]["LiveHostModel"] | null;
            context_usage?: components["schemas"]["LiveContextUsage"] | null;
            subagents?: components["schemas"]["LiveSubagent"][] | null;
            shells?: components["schemas"]["LiveShell"][] | null;
            active_shells_count: number;
            active_workers_count?: number | null;
            working?: boolean | null;
            active?: boolean | null;
            liveness?: components["schemas"]["AgentLivenessState"] | null;
            active_descendants_count?: number | null;
            active_hidden_descendants_count?: number | null;
            parent?: components["schemas"]["LiveAgentParent"] | null;
            kind?: ("cluster" | "external") | null;
            last_seen_at?: string | null;
            llm_model?: components["schemas"]["_DisplayText"] | null;
            reasoning_effort?: components["schemas"]["_DisplayText"] | null;
            spawned_at?: string | null;
            has_live_schedule?: boolean | null;
            has_live_background?: boolean | null;
            worker?: components["schemas"]["LiveSubagent"] | null;
            worker_observations?: components["schemas"]["WorkerObservation"][] | null;
        };
        MachineStatus: {
            name: string;
            serve_gateway: boolean;
            serve_agent_runner: boolean;
            serve_observability_station: boolean;
            gateway_url: string;
            up_since_at: string;
            online: boolean;
            paused: boolean | null;
            paused_reason?: ("no_state" | "startup") | null;
            description?: string | null;
            stopped_at?: string | null;
            is_staging: boolean;
            head_sha?: string | null;
            running_sha?: string | null;
            schema_mismatch?: components["schemas"]["SchemaMismatchStatus"] | null;
            identity_mismatch: boolean;
            observed_at?: string | null;
            shell_count: number;
            agent_host_online?: boolean | null;
            supervisor_online?: boolean | null;
            agent_count: number;
            session_count: number;
            agent_groups: {
                [key: string]: unknown;
            }[];
            resource?: components["schemas"]["ResourceSample"] | null;
        };
        MarkChatUnread: {
            action: "mark_chat_unread";
        };
        MemoryNoteResponse: {
            path: string;
            title: string;
            description: string | null;
            tags: string[];
            timestamp: string | null;
            meiva_agent: string | null;
            meiva_machine: string | null;
            body: string;
        };
        NodeObservationState: "responding" | "unavailable" | "unverified";
        NodeServiceKind: "entry_gateway" | "local_agent_host" | "agent_host_peer";
        NodeServiceState: "responding" | "degraded" | "unavailable" | "unverified";
        NodeStatusObservation: {
            node: string;
            state: components["schemas"]["NodeObservationState"];
            observed_at: string | null;
            services: components["schemas"]["NodeStatusService"][];
            agent_count?: null;
            up_since_at?: null;
        };
        NodeStatusService: {
            service: components["schemas"]["NodeServiceKind"];
            state: components["schemas"]["NodeServiceState"];
            observed_at: string | null;
        };
        NodeStatusSnapshot: {
            scope: "live_node_hosts";
            observed_at: string;
            nodes: components["schemas"]["NodeStatusObservation"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
            full_cluster_status: "unavailable";
        };
        NoteIconKey: string;
        NoteLabel: string;
        NoteTypeKey: string;
        Notification: {
            tag: string;
            kind: components["schemas"]["NotificationKind"];
            agent: string;
            alias: components["schemas"]["LegacyAgentAlias"] | null;
            subject: string;
            body: string | null;
        };
        NotificationKind: "question" | "unread";
        NotificationSnapshot: {
            notifications: components["schemas"]["Notification"][];
            unavailable_hosts: components["schemas"]["UnavailableHosts"];
        };
        Object: {
            ordinal: number;
            name: string;
            staged_id: string;
            size: number;
            sha256: string;
            content_type: string;
        };
        OpenQuestion: {
            id: number;
            title: string;
            content: string | null;
            created_at: string;
            question: components["schemas"]["ChoiceQuestion"] | components["schemas"]["TextQuestion"];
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
            other_text?: string | null;
            text?: string | null;
            comment?: string | null;
        };
        QuestionAnswerReceipt: {
            agent: string;
            operation_key: string;
            inbox_id: components["schemas"]["InboxId"];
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
        Receipt: {
            agent: string;
            operation_key: string;
            digest: string;
            inbox_id: components["schemas"]["InboxId"];
            inbox_operation_id: string;
        };
        ReplySuggestionResponse: {
            offer_id?: number | null;
            suggestions: string[];
            reason?: ("disabled" | "agent_not_idle" | "no_agent_text" | "not_useful" | "gate_failed" | "generation_failed" | "invalid_generation" | "client_disconnected") | null;
        };
        ResolvedConfigView: {
            model: string;
            registered: boolean;
            fields: components["schemas"]["ResolvedFieldView"][];
        };
        ResolvedFieldView: {
            name: string;
            label: string;
            env_var: string;
            description: string;
            field_type: string;
            choices?: string[] | null;
            group: string;
            effective_value: unknown;
            source: "explicit" | "model-default" | "shared-default";
            explicit_value: unknown;
            model_default: unknown;
            shared_default: unknown;
            per_agent: boolean;
            restart_required: string;
        };
        ResourceSample: {
            ts: number;
            cpu_pct: number;
            mem_used_gb: number;
            mem_total_gb: number;
            mem_pct: number;
            disk_used_gb: number;
            disk_total_gb: number;
            disk_pct: number;
            battery_percent?: number | null;
            battery_power?: ("ac" | "battery") | null;
            battery_charging?: boolean | null;
            battery_remaining_min?: number | null;
        };
        ResyncFrame: {
            type: "resync";
            head_seq: string;
            head_rev: string;
            reason: components["schemas"]["ResyncReason"];
        };
        ResyncReason: "cursor_ahead" | "cursor_behind" | "slow_consumer" | "db_rewritten";
        RuntimeAttachmentBody: {
            type: "attachment";
            text: string;
            created_at?: string | null;
            images?: string[] | null;
            image_dimensions?: (components["schemas"]["ImageDimensions"] | null)[] | null;
            image_captions?: string[] | null;
            files?: components["schemas"]["TimelineUploadFile"][] | null;
        };
        RuntimeBodyState: "available" | "no_body" | "offline" | "timeout" | "budget_exhausted" | "revision_pending" | "withdrawn" | "expired";
        RuntimeCompactBody: {
            type: "compact";
            text: string;
            created_at?: string | null;
            compact_id?: string | null;
            compact_kind: "summary" | "request";
        };
        RuntimeEventKind: "input" | "prompt" | "standing_note" | "system_return" | "reply" | "reasoning" | "tool_call" | "tool_result" | "attachment" | "timing_amendment" | "compact" | "harness_switch" | "input_ack" | "turn_opened" | "turn_ended" | "context_membership" | "fault" | "history_gap";
        RuntimeEventV2: {
            schema_version: 2;
            agent_id: number;
            seq: string;
            epoch: number;
            context_id: string;
            kind: components["schemas"]["RuntimeEventKind"];
            source_key: string;
            turn_id: string | null;
            block_id: string | null;
            provenance: components["schemas"]["RuntimeProvenance"];
            started_at: string | null;
            ended_at: string | null;
            body_state: components["schemas"]["RuntimeBodyState"];
            body?: (components["schemas"]["RuntimeTextBody"] | components["schemas"]["RuntimeInputBody"] | components["schemas"]["RuntimeReplyBody"] | components["schemas"]["RuntimeReasoningBody"] | components["schemas"]["RuntimeToolCallBody"] | components["schemas"]["RuntimeToolResultBody"] | components["schemas"]["RuntimeAttachmentBody"] | components["schemas"]["RuntimeCompactBody"] | components["schemas"]["RuntimeInputAckBody"] | components["schemas"]["RuntimeMembershipBody"] | components["schemas"]["RuntimeTimingBody"] | components["schemas"]["RuntimeFaultBody"] | components["schemas"]["RuntimeGapBody"]) | null;
            source_identity?: components["schemas"]["RuntimeSourceIdentity"] | null;
            before_pickup_id?: number | null;
            display_key?: string | null;
        };
        RuntimeFaultBody: {
            type: "fault";
            status: "failed";
            reason?: string | null;
            code: "auth" | "quota" | "transport" | "rejected" | "delivery_unknown" | "execution";
        };
        RuntimeGapBody: {
            type: "history_gap";
            reason: "withdrawn" | "expired" | "unrecoverable";
        };
        RuntimeInputAckBody: {
            type: "input_ack";
            inbound_id: number;
        };
        RuntimeInputBody: {
            type: "input";
            text: string;
            created_at?: string | null;
            source?: string | null;
            inbound_id?: number | null;
            browser_send_id?: string | null;
            quote?: components["schemas"]["Quote"] | null;
            images?: string[] | null;
            image_dimensions?: (components["schemas"]["ImageDimensions"] | null)[] | null;
            files?: components["schemas"]["TimelineUploadFile"][] | null;
        };
        RuntimeMembershipBody: {
            type: "context_membership";
            first_seq: string;
            last_seq: string;
        };
        RuntimeProvenance: "meiva" | "provider" | "inbound" | "host" | "inherited" | "unattributed";
        RuntimeReasoningBody: {
            type: "reasoning";
            text: string;
            created_at?: string | null;
            reasoning_tokens?: number | null;
        };
        RuntimeReplyBody: {
            type: "reply";
            text: string;
            created_at?: string | null;
            user_facing: boolean;
            publication_key?: string | null;
            activity_pending?: boolean | null;
        };
        RuntimeSourceIdentity: {
            message_id?: string | null;
            inbound_id?: number | null;
            block_idx?: number | null;
        };
        RuntimeTextBody: {
            type: "text";
            text: string;
            created_at?: string | null;
            source?: string | null;
            show_timestamp: boolean;
        };
        RuntimeTimingBody: {
            type: "timing_amendment";
            related_source_key: string;
            duration_ms: number;
        };
        RuntimeToolCallBody: {
            type: "tool_call";
            text: string;
            created_at?: string | null;
            source?: string | null;
            activity_pending?: boolean | null;
            sdk_calls?: components["schemas"]["SdkCall"][] | null;
        };
        RuntimeToolResultBody: {
            type: "tool_result";
            text: string;
            created_at?: string | null;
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
            agent_id: number | null;
            note: string | null;
            scheduled_for?: string | null;
        };
        SchemaMismatchStatus: {
            kind: "schema-ahead-of-code" | "schema-behind-code" | "divergent" | "invalid-migration-layout" | "unavailable";
            machine: string;
            detail: string;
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
        ShellCaptureResponse: {
            agent_id: number;
            session_id: number;
            session_name: string;
            lines: string[];
            created_at?: string | null;
            uptime_seconds: number;
            expires_at?: string | null;
            renewals: number;
            last_renewed_at?: string | null;
        };
        SkillView: {
            name: string;
            layer: "core" | "plugin" | "machine" | "untracked";
            enabled: boolean;
            modified_locally: boolean;
            origin_path?: string | null;
        };
        SkillsView: {
            skills: components["schemas"]["SkillView"][];
        };
        StagedFile: {
            file_id: string;
            name: string;
            size: number;
            content_type: string;
            sha256: string;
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
            status: "pending" | "in_progress" | "done" | "skipped";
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
        SuggestionFeedback: {
            offer_id: number;
            candidate_index: number;
            outcome: components["schemas"]["FeedbackOutcome"];
            sent_text?: string | null;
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
            image_captions?: string[] | null;
            files?: components["schemas"]["TimelineUploadFile"][] | null;
            attachments?: components["schemas"]["AttachmentInfo"][] | null;
            quote?: components["schemas"]["HostChatQuote"] | null;
            browser_send_id?: string | null;
            delivery?: components["schemas"]["InboxDelivery"] | null;
            input_origin?: string | null;
            input_sender_label?: string | null;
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
            legacy_ref?: string | null;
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
        TimelinePage: {
            head_seq: string;
            retention_floor: string;
            scanned_through: string;
            active_epoch: number | null;
            active_context_id: string | null;
            active_turn_id: string | null;
            active_turn_started_at: string | null;
            older_before_seq: string | null;
            fence: (string | null)[];
            fence_after_seq: string | null;
            reset_window: boolean;
            quote_eligible: string[];
            items: components["schemas"]["RuntimeEventV2"][];
            active_drafts?: components["schemas"]["ActiveDraftBlock"][];
            turn_openings?: components["schemas"]["TimelineTurnOpening"][];
            delivery_mode: components["schemas"]["UserDeliveryMode"];
            server_now: string;
        };
        TimelinePageV4: {
            head_seq: string;
            head_rev: string;
            items: components["schemas"]["TimelineItemV4"][];
            next_before_seq?: string | null;
            next_after_seq?: string | null;
            active_turn_id?: string | null;
            run_status: "running" | "idle" | "unavailable";
            working?: boolean | null;
            liveness?: components["schemas"]["AgentLivenessState"] | null;
            server_now: string;
        };
        TimelineStreamFrame: components["schemas"]["ItemUpsertFrame"] | components["schemas"]["ItemDeltaFrame"] | components["schemas"]["ResyncFrame"];
        TimelineTurnOpening: {
            epoch: number;
            context_id: string;
            turn_id: string;
            seq: string;
            started_at: string;
        };
        TimelineUploadFile: {
            name: string;
            size: number;
            content_type: string;
            url: string;
            width?: number | null;
            height?: number | null;
        };
        ToUserDocument: {
            content: string | null;
            version: string | null;
            modified_at: string | null;
            resources?: {
                [key: string]: components["schemas"]["ToUserResource"];
            };
        };
        ToUserResource: {
            file: string;
            name: string;
            markdown: boolean;
            version: string | null;
        };
        TriggerKind: "at" | "cron" | "every";
        UnavailableHosts: string[];
        UnitIdentity: {
            machine: string;
            home: string;
        };
        UserDeliveryMode: "naive" | "prefix";
        WorkerObservation: {
            parent: string;
            worker: components["schemas"]["LiveSubagent"];
        };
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
        WorkspaceFileChunk: {
            content_base64: string;
            name: string;
            size: number;
            content_type: string;
            version: string;
            next_offset: number | null;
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

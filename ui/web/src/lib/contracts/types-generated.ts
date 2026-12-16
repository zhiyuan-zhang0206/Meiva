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
            operation_key: string;
            action: "advance_chat_seen";
            up_to_id: string;
        };
        AdvancePublicationSeen: {
            action: "advance_seen";
            up_to_id: number;
        };
        AgentAvailability: {
            reason: components["schemas"]["AvailabilityReason"];
            observed_at: string;
            evidence_at?: string | null;
        };
        AgentCard: {
            agent_id: number;
            spawner: string;
            fork_source_agent_id: number | null;
            display_to_user: boolean;
            active_schedules_count: number;
            active_shells_count: number;
            active_workers_count: number;
            status: components["schemas"]["AgentStatus"];
            harness: components["schemas"]["Harness"];
            capabilities: components["schemas"]["HarnessCapabilities"];
            spawned_at: string;
            last_active_at: string;
            last_inbound_at: string;
            label: string | null;
            machine: string;
            supports_vision: boolean | null;
            llm_model: string | null;
            reasoning_effort: string | null;
            liveness_state: components["schemas"]["LivenessState"];
            availability?: components["schemas"]["AgentAvailability"] | null;
            observation: components["schemas"]["AgentObservation"];
            has_pending_question: boolean;
            has_unread_user_messages: boolean;
            harness_exit_code?: number | null;
            harness_exit_at?: string | null;
            agent_uuid?: string | null;
            manual_unread_revision?: string | null;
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
        AgentDirectoryCard: {
            agent_id: number;
            spawner: string;
            fork_source_agent_id: number | null;
            display_to_user: boolean;
            active_schedules_count: number;
            active_shells_count: number;
            active_workers_count: number;
            status: components["schemas"]["AgentStatus"];
            harness: components["schemas"]["Harness"];
            capabilities: components["schemas"]["HarnessCapabilities"];
            spawned_at: string;
            last_active_at: string;
            last_inbound_at: string;
            label: string | null;
            machine: string;
            supports_vision: boolean | null;
            llm_model: string | null;
            reasoning_effort: string | null;
            liveness_state: components["schemas"]["LivenessState"];
            availability?: components["schemas"]["AgentAvailability"] | null;
            observation: components["schemas"]["AgentObservation"];
            has_pending_question: boolean;
            has_unread_user_messages: boolean;
            harness_exit_code?: number | null;
            harness_exit_at?: string | null;
            permanent_reject_streak: number;
            last_permanent_reject_reason?: string | null;
        };
        AgentDirectoryPage: {
            agents: components["schemas"]["AgentDirectoryCard"][];
            next_cursor: number | null;
        };
        AgentInspectLive: {
            agent_id: number;
            machine: string;
            status: string;
            liveness_state: components["schemas"]["LivenessState"];
            last_probe_at?: string | null;
            observation?: components["schemas"]["AgentObservation"] | null;
            spawned_at: string;
            background_work: components["schemas"]["InspectorBackgroundWork"];
            schedules?: components["schemas"]["InspectorScheduleInfo"][];
            config_overlay: {
                [key: string]: unknown;
            };
        };
        AgentInspectStatistics: {
            agent_id: number;
            window_hours?: components["schemas"]["StatsWindowHours"] | null;
            applied_window_hours?: number | null;
            cost: components["schemas"]["AgentCost"];
        };
        AgentLineage: {
            agent_id: number;
            spawner: string;
            fork_source_agent_id: number | null;
        };
        AgentMachineRow: {
            name: string;
            description?: string | null;
            live: boolean;
            is_staging: boolean;
        };
        AgentMessageEnqueued: {
            status: components["schemas"]["AgentStatus"];
            inbound_id?: number | null;
            duplicate: boolean;
        };
        AgentObservation: {
            machine_probe_at?: string | null;
            machine_probe_valid_until?: string | null;
            runtime_host: "unknown";
        };
        AgentRoster: {
            agents: components["schemas"]["AgentCard"][];
            ancestors: components["schemas"]["AgentLineage"][];
            nodes?: {
                [key: string]: components["schemas"]["RosterNodeState"];
            } | null;
        };
        AgentRow: {
            agent_id: number;
            display_to_user: boolean;
            spawner: string;
            fork_source_agent_id: number | null;
            fork_source_checkpoint_id: string | null;
            status: components["schemas"]["AgentStatus"];
            harness: components["schemas"]["Harness"];
            capabilities: components["schemas"]["HarnessCapabilities"];
            spawned_at: string;
            last_active_at: string;
            last_inbound_at: string;
            label: string | null;
            machine: string;
            supports_vision: boolean | null;
            llm_model?: string | null;
            reasoning_effort?: string | null;
            config_overlay?: {
                [key: string]: unknown;
            } | null;
            liveness_state: components["schemas"]["LivenessState"];
            last_probe_at: string | null;
            last_launch_attempt_id?: string | null;
            availability?: components["schemas"]["AgentAvailability"] | null;
            observation?: components["schemas"]["AgentObservation"] | null;
            questions_awaiting_response: components["schemas"]["OpenQuestion"][];
            has_unread_user_messages: boolean;
            harness_exit_code?: number | null;
            harness_exit_at?: string | null;
            last_turn_fatal_at?: string | null;
            last_turn_fatal_reason?: string | null;
            permanent_reject_streak: number;
            last_permanent_reject_reason?: string | null;
        };
        AgentStatus: "running" | "idling";
        AgentVisibilityResult: {
            display_to_user: boolean;
            supported: boolean;
        };
        AnswerQuestions: {
            expected_ids: number[];
            results: components["schemas"]["QuestionResult"][];
        };
        AttentionCounts: {
            unread_agents: number;
            open_questions: number;
        };
        AttentionFocusIn: {
            client_id: string;
            agent_id: number | null;
        };
        AvailabilityReason: "unknown" | "host_unavailable" | "awaiting_admission" | "admitted" | "launch_unreachable" | "launch_rejected" | "launch_unknown";
        BackgroundTask: {
            task_id: string;
            kind: "shell";
            source: "platform" | "harness";
            harness?: components["schemas"]["Harness"] | null;
            status: "running";
            label: string | null;
            started_at?: string | null;
            inspectable: boolean;
            uptime_seconds?: number | null;
            shell_session_id?: number | null;
            expires_at?: string | null;
        };
        BackgroundTaskUnavailable: {
            kind: "unavailable";
            reason: "expired" | "offline";
        };
        ChatViewState: {
            hidden: boolean;
            unread: boolean;
            seen_id: string;
            manual_unread_revision: string | null;
        };
        ChatViewWrite: components["schemas"]["SetChatVisibility"] | components["schemas"]["AdvanceChatSeen"] | components["schemas"]["MarkChatUnread"] | components["schemas"]["ClearChatUnread"];
        ChoiceQuestion: {
            note_suggestion?: string | null;
            type: "multi_select" | "single_select";
            options: components["schemas"]["QuestionOption"][];
            allow_other: boolean;
        };
        ClearChatUnread: {
            operation_key: string;
            action: "clear_chat_unread";
            observed_revision: string;
        };
        ClearPublicationUnread: {
            action: "clear";
            observed_revision: string;
        };
        ClusterPanel: {
            current_machine: string;
            current_serve_gateway: boolean;
            current_serve_agent_runner: boolean;
            current_serve_observability_station: boolean;
            current_paused: boolean;
            machines: components["schemas"]["MachineStatus"][];
        };
        ClusterPluginSaved: {
            name: string;
            enabled: boolean;
            restart_required: boolean;
        };
        ClusterPluginView: {
            name: string;
            enabled: boolean;
            description: string;
            display_name?: string | null;
            user_toggleable: boolean;
            category: "provider" | "builtin" | "extension";
            provider_kinds?: ("llm" | "decision")[];
        };
        ClusterPluginsView: {
            plugins: components["schemas"]["ClusterPluginView"][];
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
        CompactAgentResponse: {
            inbound_id: number;
        };
        ConfigFieldWriteResult: {
            ok: boolean;
            reason?: string | null;
        };
        ConfigNormalization: {
            requested: string;
            resolved: string;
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
        DeclarativeTriggerKind: "at" | "cron" | "every";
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
        FiringAlerts: {
            state: "ok" | "unavailable" | "not_configured";
            firing?: number | null;
            critical?: number | null;
            error?: number | null;
            warning?: number | null;
        };
        Harness: "meiva" | "claude_code" | "codex" | "antigravity";
        HarnessAvailability: {
            harness: components["schemas"]["Harness"];
            status: "available" | "unavailable" | "unknown";
            reason: string;
            launchable: boolean;
            billing: components["schemas"]["HarnessBilling"];
            models?: components["schemas"]["HarnessModelOption"][];
        };
        HarnessBilling: "api" | "subscription";
        HarnessCapabilities: {
            can_fork: boolean;
            can_compact: boolean;
            can_attach: boolean;
            can_restart_while_running: boolean;
            has_context_meter: boolean;
        };
        HarnessModelOption: {
            id: string;
            reasoning_effort_options?: string[];
            reasoning_effort_default?: string | null;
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
        HostScheduleEntry: {
            schedule_key: string;
            host: string;
            scope: components["schemas"]["HostScheduleScope"];
            scope_agent?: string | null;
            id: number;
            name: string;
            description?: string | null;
            command: string;
            enabled: boolean;
            status: string;
            last_error?: string | null;
            created_at?: string | null;
            updated_at?: string | null;
            machine: string;
            agent_id?: number | null;
            created_by_agent_id?: number | null;
            plugin_name?: string | null;
            managed: boolean;
            trigger_kind: components["schemas"]["TriggerKind"];
            run_at?: string | null;
            cron_expr?: string | null;
            interval_seconds?: number | null;
            timezone: string;
            timeout_seconds: number;
            next_launch_at?: string | null;
            placement_status: "ok" | "unregistered" | "paused" | "stopped" | "offline";
            placement_reason?: string | null;
        };
        HostScheduleScope: "machine" | "local_agent" | "external";
        HostScheduleTarget: {
            host: string;
            scope: components["schemas"]["HostScheduleScope"];
            id: number;
            scope_agent?: string | null;
        };
        HostSchedulesSnapshot: {
            observed_at: string;
            schedules: components["schemas"]["HostScheduleEntry"][];
            unavailable_nodes: string[];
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
        InspectorBackgroundWork: {
            tasks: components["schemas"]["BackgroundTask"][];
            meiva_workers?: components["schemas"]["MeivaWorker"][];
            shells_available: boolean;
        };
        InspectorScheduleInfo: {
            id?: number | null;
            external_id?: string | null;
            source: "platform" | "harness";
            harness?: components["schemas"]["Harness"] | null;
            name: string;
            enabled: boolean;
            status: string;
            trigger_kind: "at" | "cron" | "every";
            cron_expr?: string | null;
            interval_seconds?: number | null;
            run_at?: string | null;
            next_launch_at?: string | null;
            host_agent_id?: number | null;
            created_by_agent_id?: number | null;
            machine: string;
            placement_status: "ok" | "unregistered" | "paused" | "stopped" | "offline";
            placement_reason?: string | null;
        };
        InterruptAgentResponse: {
            status: components["schemas"]["InterruptResult"];
        };
        InterruptResult: "interrupted" | "not_running";
        InventoryAggregate: {
            machines: string[];
            unreachable: string[];
            plugins: components["schemas"]["InventoryItemAggregate"][];
            mcp_servers: components["schemas"]["InventoryItemAggregate"][];
        };
        InventoryItemAggregate: {
            name: string;
            kind: string;
            description: string;
            hosts: {
                [key: string]: components["schemas"]["InventoryItemHostState"];
            };
        };
        InventoryItemHostState: {
            present: boolean;
            enabled: boolean;
            can_enable?: boolean | null;
            reason?: string | null;
        };
        InventoryItemWriteResult: {
            ok: boolean;
            reason?: string | null;
        };
        InventoryWriteResult: {
            applied: boolean;
            plugin_results: {
                [key: string]: components["schemas"]["InventoryItemWriteResult"];
            };
            mcp_results: {
                [key: string]: components["schemas"]["InventoryItemWriteResult"];
            };
        };
        LiveGeneration: number;
        LiveHostModel: {
            model: components["schemas"]["_DisplayText"];
            reasoning_effort: components["schemas"]["_DisplayText"] | null;
        };
        LiveHostPeerObservation: {
            node: string;
            state: components["schemas"]["LiveHostState"];
        };
        LiveHostState: "responding" | "unavailable" | "unverified";
        LiveHostStatus: {
            node: string;
            observed_at: string;
            peers: components["schemas"]["LiveHostPeerObservation"][];
        };
        LiveHostUsage: {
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
        };
        LiveOperatorAgent: {
            agent: string;
            generation: components["schemas"]["LiveGeneration"];
            harness: components["schemas"]["Harness"];
            node: components["schemas"]["LiveNodeID"];
            capabilities: components["schemas"]["LiveOperations"];
            alias?: string | null;
            status?: ("running" | "idling") | null;
            chat_view?: components["schemas"]["ChatViewState"] | null;
            active_schedules?: components["schemas"]["ActiveSchedule"][] | null;
            host_model?: components["schemas"]["LiveHostModel"] | null;
            subagents?: components["schemas"]["LiveSubagent"][] | null;
            shells?: components["schemas"]["LiveShell"][] | null;
            worker_observations?: components["schemas"]["WorkerObservation"][] | null;
            active_shells_count: number;
            active_workers_count?: number | null;
            parent_alias?: string | null;
            worker_parent?: string | null;
            worker?: components["schemas"]["LiveSubagent"] | null;
            kind?: ("cluster" | "external") | null;
            client_name?: string | null;
            last_seen_at?: string | null;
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
            harness: components["schemas"]["Harness"];
            node: string;
            model?: string | null;
            started_at?: string | null;
            last_active_at?: string | null;
            display_to_user: boolean;
            active_shells_count: number;
            active_schedules_count: number;
            active_workers_count: number;
        };
        LiveSubscriptionBalances: {
            observed_at: string;
            entries: components["schemas"]["SubscriptionBalance"][];
            unavailable_nodes: string[];
        };
        LivenessState: "online" | "offline" | "unknown";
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
            operation_key: string;
            action: "mark_chat_unread";
        };
        MarkPublicationUnread: {
            action: "mark";
        };
        MarkSeen: {
            up_to_id: number;
        };
        MeivaWorker: {
            id?: number | null;
            external_id?: string | null;
            source: "platform" | "harness";
            label: string | null;
            status: components["schemas"]["AgentStatus"];
            harness: components["schemas"]["Harness"];
            last_active_at?: string | null;
            started_at?: string | null;
            active_shells_count: number;
            active_schedules_count: number;
            active_workers_count: number;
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
        ModelInfo: {
            provider: string;
            context_window: number;
            pricing?: components["schemas"]["ModelPricing"] | null;
            reference_tps?: components["schemas"]["ReferenceTps"] | null;
            fast_of?: string | null;
            reasoning_effort_options?: string[] | null;
            reasoning_effort_default?: string | null;
            superseded_by?: string | null;
        };
        ModelPricing: {
            input: number;
            cache_read: number;
            output: number;
            cache_write_5m?: number | null;
            cache_write_1h?: number | null;
            cache_write_30m?: number | null;
        };
        ModelsResponse: {
            providers: {
                [key: string]: string[];
            };
            models: {
                [key: string]: components["schemas"]["ModelInfo"];
            };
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
            full_cluster_status: "unavailable";
        };
        Object: {
            ordinal: number;
            name: string;
            staged_id: string;
            size: number;
            sha256: string;
            content_type: string;
        };
        OngoingDocument: {
            content: string | null;
            version: string | null;
            modified_at: string | null;
        };
        OpenQuestion: {
            id: number;
            title: string;
            content: string | null;
            created_at: string;
            question: components["schemas"]["ChoiceQuestion"] | components["schemas"]["TextQuestion"];
        };
        PendingInbound: {
            id: number;
            source: string | null;
            sender: "user" | "agent" | "automation" | "system";
            content: string;
            images: string[] | null;
            files?: components["schemas"]["TimelineUploadFile"][] | null;
            quote?: components["schemas"]["Quote"] | null;
            created_at: string;
            browser_send_id?: string | null;
        };
        PluginStat: {
            plugin: string;
            id: string;
            value: string;
            detail: string | null;
            status: "ok" | "warn" | "error";
            updated_at: string;
            updated_by: string | null;
            resets?: components["schemas"]["StatReset"][];
        };
        PublicationReadQueued: {
            state: "queued";
            operation_key: string;
        };
        PublicationReadResult: {
            state: "applied";
            seen_id: number;
            manual_unread_revision: string | null;
        };
        QuestionAnswer: {
            option_ids?: string[];
            other_text?: string | null;
            text?: string | null;
            comment?: string | null;
        };
        QuestionItem: {
            id: number;
            agent_id: number;
            agent_label: string | null;
            title: string;
            content: string | null;
            created_at: string;
            resolved_at?: string | null;
            resolution?: string | null;
            reply?: string | null;
            question: components["schemas"]["ChoiceQuestion"] | components["schemas"]["TextQuestion"];
            answer?: components["schemas"]["QuestionAnswer"] | null;
            source_verified_by?: string | null;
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
            skip?: boolean;
        };
        QuestionsFeed: {
            awaiting: components["schemas"]["QuestionItem"][];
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
        QuoteV2: {
            source_key: string;
            seq?: string | null;
            selection: string;
        };
        ReferenceTps: {
            display: string;
            source_url: string;
            source_checked_at: string;
            note: string;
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
        RestartAgentResponse: {
            status: components["schemas"]["RestartResult"];
        };
        RestartResult: "enqueued";
        RetryLaunchAccepted: {
            agent_id: number;
            prior_attempt_id: string;
            launch_attempt_id: string;
            accepted_at: string;
            accepted: true;
            execution_observed: false;
        };
        RosterNodeState: {
            watermark: string | null;
            liveness_state: components["schemas"]["LivenessState"];
        };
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
        RuntimeProvenance: "native" | "provider" | "inbound" | "host" | "inherited" | "unattributed";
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
        ScheduleCreate: {
            name: string;
            trigger_kind: components["schemas"]["DeclarativeTriggerKind"];
            script?: string | null;
            message?: string | null;
            target_agent_id?: number | null;
            run_at?: string | null;
            cron_expr?: string | null;
            interval_seconds?: number | null;
            timezone?: string | null;
            timeout_seconds: number;
            command: string;
            description?: string | null;
            enabled: boolean;
            machine?: string | null;
            host_agent_id?: number | null;
            created_by_agent_id?: number | null;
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
        ScheduleSummary: {
            id: number;
            name: string;
            description: string | null;
            command: string;
            enabled: boolean;
            status: string;
            last_error: string | null;
            created_at: string;
            updated_at: string;
            machine: string;
            host_plugin?: string | null;
            host_agent_id?: number | null;
            created_by_agent_id?: number | null;
            managed: boolean;
            trigger_kind: components["schemas"]["TriggerKind"];
            run_at?: string | null;
            cron_expr?: string | null;
            interval_seconds?: number | null;
            timezone: string;
            timeout_seconds: number;
            next_launch_at?: string | null;
            placement_status: "ok" | "unregistered" | "paused" | "stopped" | "offline";
            placement_reason?: string | null;
        };
        ScheduleUpdate: {
            name?: string | null;
            script?: string | null;
            command?: string | null;
            description?: string | null;
            enabled?: boolean | null;
            machine?: string | null;
            host_agent_id?: number | null;
            timeout_seconds?: number | null;
        };
        ScheduleView: {
            id: number;
            name: string;
            description: string | null;
            command: string;
            enabled: boolean;
            status: string;
            last_error: string | null;
            created_at: string;
            updated_at: string;
            machine: string;
            host_plugin?: string | null;
            host_agent_id?: number | null;
            created_by_agent_id?: number | null;
            managed: boolean;
            trigger_kind: components["schemas"]["TriggerKind"];
            run_at?: string | null;
            cron_expr?: string | null;
            interval_seconds?: number | null;
            timezone: string;
            timeout_seconds: number;
            next_launch_at?: string | null;
            placement_status: "ok" | "unregistered" | "paused" | "stopped" | "offline";
            placement_reason?: string | null;
            script: string;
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
        SeenResult: {
            seen_id: number;
            advanced: boolean;
        };
        ServiceItem: {
            name: string;
            label: string;
            online: boolean | null;
            pid: number | null;
            detail: string | null;
        };
        ServicesStatus: {
            items: components["schemas"]["ServiceItem"][];
        };
        SetChatVisibility: {
            operation_key: string;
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
        ShellTaskDetail: {
            kind: "shell";
            task: components["schemas"]["BackgroundTask"];
            shell_session_id: number;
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
        SpawnAgentRequest: {
            prompt?: string | null;
            spawner: string;
            display_to_user?: boolean | null;
            fork_from?: number | null;
            prompt_source?: string | null;
            machine?: string | null;
            config?: {
                [key: string]: unknown;
            } | null;
            label?: string | null;
        };
        SpawnedAgent: {
            id: number;
            config_normalized?: components["schemas"]["ConfigNormalization"] | null;
            accepted?: boolean | null;
            execution_observed?: boolean | null;
            reason?: components["schemas"]["AvailabilityReason"] | null;
            observed_at?: string | null;
        };
        StagedFile: {
            file_id: string;
            name: string;
            size: number;
            content_type: string;
            sha256: string;
        };
        StatReset: {
            label: string;
            resets_at: string;
        };
        StatsAttention: {
            switches: number;
            looks: number;
            glances: number;
            looks_without_message: number;
            focused_seconds: number;
            mean_look_seconds: number | null;
            quiet_seconds: number | null;
            messages: number;
        };
        StatsDashboard: {
            working_count: number;
            window_hours: components["schemas"]["StatsWindowHours"];
            applied_window_hours?: number | null;
            tokens: components["schemas"]["StatsTokens"];
            cost_usd: number;
            subscription_cost_usd: number;
            usage_unpriced_calls: number;
            usage_incomplete_reports: number;
            openai_cost_usd?: number | null;
            anthropic_cost_usd?: number | null;
            google_cost_usd?: number | null;
            alerts: components["schemas"]["FiringAlerts"];
            plugin_stats: components["schemas"]["PluginStat"][];
            attention: components["schemas"]["StatsAttention"];
            as_of?: string | null;
        };
        StatsTokens: {
            input: number;
            output: number;
            cache_read: number;
            cache_hit_pct: number | null;
        };
        StatsWindowHours: 0 | 1 | 6 | 24 | 72 | 168 | 720;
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
        SystemStatus: {
            services: components["schemas"]["ServicesStatus"];
            cluster: components["schemas"]["ClusterPanel"];
        };
        TextQuestion: {
            note_suggestion?: string | null;
            type: "text";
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
            legacy_html: boolean;
        };
        ToUserResource: {
            file: string;
            name: string;
            markdown: boolean;
            version: string | null;
        };
        TokenUsageResponse: {
            input_tokens: number;
            output_tokens: number;
            reasoning_tokens: number;
            max_input_tokens: number;
            soft_compact_tokens: number;
            hard_compact_tokens: number;
        };
        TriggerKind: "at" | "cron" | "every";
        UiContributionsResponse: {
            stats: components["schemas"]["UiStatContribution"][];
        };
        UiStatContribution: {
            plugin: string;
            id: string;
            label: string;
        };
        UnitIdentity: {
            machine: string;
            home: string;
        };
        UploadSendRequest: {
            file_ids: string[];
            text: string;
            quote?: components["schemas"]["Quote"] | null;
            quote_v2?: components["schemas"]["QuoteV2"] | null;
        };
        UserDeliveryMode: "naive" | "prefix" | "sdk";
        UserMessage: {
            content: string | null;
            suggestions: string[];
            id: number;
            agent_id: number;
            mode: components["schemas"]["UserDeliveryMode"];
            source_key: string;
            created_at: string;
            seen: boolean;
            body_state?: "temporarily_unavailable" | null;
        };
        UserMessageFeed: {
            mode: components["schemas"]["UserDeliveryMode"];
            seen_id: number;
            items: components["schemas"]["UserMessage"][];
        };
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
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export type operations = Record<string, never>;

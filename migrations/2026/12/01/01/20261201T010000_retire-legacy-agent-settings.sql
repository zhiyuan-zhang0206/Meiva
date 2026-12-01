UPDATE public.agents_meta
SET termination_source = NULL
WHERE termination_source IS NOT NULL;

DELETE FROM public.user_settings
WHERE key IN (
    'display.show_terminated',
    'display.show_agent_status',
    'display.sidebar_view_mode',
    'display.sidebar_sort'
);

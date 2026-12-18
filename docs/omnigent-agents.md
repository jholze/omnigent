# Agent team — jholze/omnigent

The [Lead configuration](../agents/lead/config.yaml) defines the worker roles
and their registered agent IDs. The requirements worker writes the issue
contract. The test author writes tests and the tester runs them.

1. In the Lead session, call `sys_session_create` with the worker's `agent_id`,
   a task-specific `title`, and the brief as `message`. The default placement
   creates a child of the Lead. Include the worktree, branch and pinned commit
   SHA in the brief.
2. For follow-up work, call `sys_session_send` with the returned
   `conversation_id` as `session_id` and the follow-up as `args`.
3. When the child finishes, call `sys_read_inbox` for its result.

For a handoff to an existing peer session, use `sys_session_message` with
that session's `session_id` and the handoff text as `message`. Read the reply
with `sys_session_get_history`.

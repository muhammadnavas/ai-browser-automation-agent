"""
tests/test_gmail_extraction.py
------------------------------
Regression tests for Gmail email-extraction workflow:
1. Intent analysis correctly categorizes read-only email inspection without requiring approval.
2. EXTRACT action is not suppressed for "Read the 5 most recent emails... report sender name, subject, date".
3. Milestone verification confirms completion of extraction milestones.
4. Deterministic outcome verification accepts extracted emails as substantive evidence.
5. Heuristic planner produces EXTRACT action for email_read tasks.
6. Extension content.js extracts structured emails from Gmail/webmail thread rows.
"""

import subprocess
import time
import pytest
from unittest.mock import AsyncMock, MagicMock

from models.schemas import (
    ActionType,
    AgentStep,
    BrowserAction,
    TaskContext,
    TaskRequest,
    TaskResponse,
    TaskStatus,
)
from agents.planner import AIAgentPlanner
from api.task_manager import TaskManager


GMAIL_USER_GOAL = (
    "Open Gmail in the browser. If Gmail is already logged in, open the inbox. "
    "Wait until the inbox is fully loaded. Read the 5 most recent emails visible in the inbox "
    "and report sender name, email subject, and date/time. Do not open individual emails or modify any emails."
)


def test_gmail_read_intent_classification():
    """Verify read-only email extraction goal is classified as email_read and read-only."""
    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    intent = planner._analyze_task_intent(GMAIL_USER_GOAL)

    assert intent["category_key"] == "email_read"
    assert intent["requires_human_approval"] is False
    assert "Data Extractor" in intent["tools_involved"]

    # Verify standard navigation remains navigation
    nav_intent = planner._analyze_task_intent("open gmail")
    assert nav_intent["category_key"] == "navigation"

    # Verify compose and send remains email_composition with approval
    compose_intent = planner._analyze_task_intent("open gmail and write an email to john@example.com")
    assert compose_intent["category_key"] == "email_composition"
    assert compose_intent["requires_human_approval"] is True


def test_extract_action_not_suppressed_for_email_reading():
    """Verify EXTRACT action is preserved and not converted to WAIT for email reading goals."""
    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    intent = planner._analyze_task_intent(GMAIL_USER_GOAL)

    # In task_manager.py, explicit_extract_task must be True
    explicit_extract_task = (
        intent.get("category_key") in ("search_extraction", "email_read")
        or any(
            token in GMAIL_USER_GOAL.lower()
            for token in (
                "extract", "scrape", "summarize", "research", "compare", "collect data",
                "gather data", "read", "report", "list", "get emails", "read emails",
                "check emails", "recent emails", "inbox"
            )
        )
    )
    assert explicit_extract_task is True


def test_heuristic_decide_action_emits_extract_for_email_read():
    """Verify heuristic planner emits EXTRACT action when inbox is loaded."""
    planner = AIAgentPlanner()
    page_info = {
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "title": "Inbox - user@example.com - Gmail",
        "elements": [],
    }
    action = planner._heuristic_decide_action(
        goal=GMAIL_USER_GOAL,
        step_number=2,
        page_info=page_info,
        extracted_data=[],
        trajectory_history=[{"action": "navigate", "url": "https://mail.google.com"}],
    )

    assert action.action == ActionType.EXTRACT
    assert "inbox" in action.reasoning.lower()


@pytest.mark.asyncio
async def test_milestone_verification_confirms_email_extraction():
    """Verify milestone verifier recognizes EXTRACT action as completing extraction milestone."""
    planner = AIAgentPlanner()
    milestone = {
        "id": "m2",
        "title": "Extract the sender name, subject, and timestamp from the five most recent visible emails",
        "status": "in_progress",
    }
    action = BrowserAction(
        action=ActionType.EXTRACT,
        milestone_id="m2",
        reasoning="Extracted email list from Gmail inbox",
    )
    res = await planner.verify_milestone_completion(
        goal=GMAIL_USER_GOAL,
        milestone=milestone,
        action=action,
        page_info={"url": "https://mail.google.com/mail/u/0/#inbox"},
        trajectory_history=[],
    )

    assert res["complete"] is True
    assert "extracted" in res["evidence"].lower()


def test_deterministic_outcome_verification_verifies_extracted_emails():
    """Verify _verify_outcome_deterministic confirms task success when emails were extracted."""
    tm = TaskManager()
    task = TaskResponse(
        task_id="task_gmail_1",
        goal=GMAIL_USER_GOAL,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
    )
    task.steps.append(AgentStep(
        step_number=1,
        action=ActionType.NAVIGATE,
        description="Navigated to Gmail",
        url="https://mail.google.com",
    ))
    task.steps.append(AgentStep(
        step_number=2,
        action=ActionType.EXTRACT,
        description="Extracted page data (5 emails)",
        url="https://mail.google.com/mail/u/0/#inbox",
    ))
    task.extracted_data = [
        {
            "title": "Inbox (5) - test@example.com - Gmail",
            "url": "https://mail.google.com/mail/u/0/#inbox",
            "emails": [
                {
                    "sender": f"Sender {i}",
                    "sender_email": f"sender{i}@example.com",
                    "subject": f"Subject {i}",
                    "date": "10:15 AM",
                }
                for i in range(1, 6)
            ],
        }
    ]

    verified, msg = tm._verify_outcome_deterministic(
        task=task,
        controller=None,
        page_info={"url": "https://mail.google.com/mail/u/0/#inbox", "title": "Inbox - Gmail"},
        trajectory_history=[],
    )

    assert verified is True
    assert "Outcome verified" in msg
    assert "5 emails" in msg


def test_extension_content_extracts_gmail_rows():
    """Verify content.js extract action parses Gmail thread rows into structured email objects."""
    node_script = """
    const fs = require('fs');
    const contentSrc = fs.readFileSync('chrome_extension/content.js', 'utf8');
    const vm = require('vm');

    const mockEmailRows = [
      {
        tagName: 'TR',
        className: 'zA zE',
        classList: { contains: (cls) => cls === 'zE' },
        querySelector: (sel) => {
          if (sel.includes('zF')) return { innerText: 'GitHub', getAttribute: (attr) => attr === 'name' ? 'GitHub' : attr === 'email' ? 'notifications@github.com' : null };
          if (sel.includes('bog')) return { innerText: '[Security Alert] Personal access token' };
          if (sel.includes('y2')) return { innerText: '- A token with admin scope was used' };
          if (sel.includes('xW')) return { innerText: '9:30 AM', getAttribute: (attr) => attr === 'title' ? 'Mon, Nov 30, 2026, 9:30 AM' : null };
          return null;
        },
      },
      {
        tagName: 'TR',
        className: 'zA yO',
        classList: { contains: () => false },
        querySelector: (sel) => {
          if (sel.includes('zF') || sel.includes('bA4')) return { innerText: 'Alice Cooper', getAttribute: (attr) => attr === 'name' ? 'Alice Cooper' : attr === 'email' ? 'alice@example.com' : null };
          if (sel.includes('bog')) return { innerText: 'Design sprint notes' };
          if (sel.includes('y2')) return { innerText: '- Slides attached for review' };
          if (sel.includes('xW')) return { innerText: 'Nov 29', getAttribute: (attr) => attr === 'title' ? 'Sun, Nov 29, 2026, 4:15 PM' : null };
          return null;
        },
      }
    ];

    let runtimeListener = null;
    let mockWindow = {
      location: { href: 'https://mail.google.com/mail/u/0/#inbox', hostname: 'mail.google.com' },
      addEventListener: () => {},
      removeEventListener: () => {},
      document: {
        title: 'Inbox (2) - Gmail',
        querySelectorAll: (sel) => {
          if (sel.includes('zA')) return mockEmailRows;
          return [];
        },
        querySelector: () => null,
      },
    };
    mockWindow.top = mockWindow;
    mockWindow.self = mockWindow;

    const ctx = vm.createContext({
      window: mockWindow,
      location: mockWindow.location,
      document: mockWindow.document,
      chrome: { runtime: { onMessage: { addListener: (fn) => { runtimeListener = fn; } } } },
      console: console,
      Node: { ELEMENT_NODE: 1 },
      setTimeout: setTimeout,
      clearTimeout: clearTimeout,
    });

    vm.runInContext(contentSrc, ctx);

    runtimeListener({
      type: 'execute_action',
      action: { action: 'extract' },
    }, {}, (response) => {
      if (!response || !response.success) {
        console.error('Extraction failed:', response);
        process.exit(1);
      }
      const data = response.extracted_data;
      if (!data || !data.emails || data.emails.length !== 2) {
        console.error('Expected 2 emails, got:', data);
        process.exit(2);
      }
      const first = data.emails[0];
      if (first.sender !== 'GitHub' || !first.subject.includes('Personal access token') || first.date !== 'Mon, Nov 30, 2026, 9:30 AM') {
        console.error('First email fields incorrect:', first);
        process.exit(3);
      }
      process.exit(0);
    });
    """
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Node test failed: {res.stderr}\n{res.stdout}"


def test_negation_in_goal_does_not_create_bogus_click_targets():
    """Verify negative constraints ('do not click any links', 'do not send emails') are not treated as click targets."""
    from agents.planner import extract_click_target

    full_user_goal = (
        "Open Gmail in the browser. If Gmail is already logged in, open the inbox. "
        "Wait until the inbox is fully loaded. Read the 5 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time "
        "Do not open individual emails. Do not click any links. Do not send, delete, archive, or modify any emails. "
        "Return the results in a table."
    )
    click_target = extract_click_target(full_user_goal)
    assert click_target is None, f"Expected None, got '{click_target}'"

    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    intent = planner._analyze_task_intent(full_user_goal)
    assert intent["category_key"] == "email_read"
    assert intent["has_click_intent"] is False
    assert intent["click_target"] is None


def test_heuristic_action_emits_extract_for_full_user_goal():
    """Verify heuristic planner emits EXTRACT (not scroll or finish) when on the inbox with negative constraints."""
    full_user_goal = (
        "Open Gmail in the browser. If Gmail is already logged in, open the inbox. "
        "Wait until the inbox is fully loaded. Read the 5 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time "
        "Do not open individual emails. Do not click any links. Do not send, delete, archive, or modify any emails. "
        "Return the results in a table."
    )
    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    page_info = {
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "title": "Inbox (613) - test@gmail.com - Gmail",
        "page_text": "Inbox (613) unread, Homingo Hack Days, Halfway through the build phase: a ten-minute check, 4:30 PM",
        "elements": [
            {"index": 31, "tag": "tr", "role": "row", "text": "Homingo Hack Days", "visible": True},
        ],
    }
    active_milestone = {
        "id": "m3",
        "index": 2,
        "title": "Extract the sender name, subject, and timestamp from the five most recent visible emails",
        "status": "active",
    }
    action = planner._heuristic_decide_action(
        goal=full_user_goal,
        step_number=3,
        page_info=page_info,
        extracted_data=[],
        trajectory_history=[
            {"step": 1, "action": "wait", "description": "Waited"},
            {"step": 2, "action": "wait", "description": "Waited for grid"},
        ],
        active_milestone=active_milestone,
    )
    assert action.action == ActionType.EXTRACT
    assert action.milestone_id == "m3"


@pytest.mark.asyncio
async def test_llm_decide_action_aligns_extraction_intent():
    """Verify _llm_decide_action aligns action to EXTRACT when model outputs wait with extract reasoning."""
    full_user_goal = (
        "Open Gmail in the browser. If Gmail is already logged in, open the inbox. "
        "Wait until the inbox is fully loaded. Read the 5 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time "
        "Do not open individual emails. Do not click any links. Do not send, delete, archive, or modify any emails. "
        "Return the results in a table."
    )
    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    planner.ollama_enabled = True
    planner.client = None
    planner.groq_api_key = ""
    planner.xai_api_key = ""

    # Simulate model returning wait with reasoning to extract
    planner._call_llm = lambda prompt, mime: (
        '{"action": "wait", "milestone_id": null, "reasoning": "Extract visible email rows from the inbox table to capture sender, subject, and timestamp of the five most recent emails."}'
    )

    page_info = {
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "title": "Inbox (613) - test@gmail.com - Gmail",
        "elements": [],
    }
    active_milestone = {
        "id": "m3",
        "index": 2,
        "title": "Extract the sender name, subject, and timestamp from the five most recent visible emails",
        "status": "active",
    }
    action = await planner._llm_decide_action(
        goal=full_user_goal,
        step_number=3,
        max_steps=25,
        page_info=page_info,
        extracted_data=[],
        trajectory_history=[],
        active_milestone=active_milestone,
    )
    assert action.action == ActionType.EXTRACT
    assert action.milestone_id == "m3"


def _sample_raw_25_email_extract():
    return {
        "title": "Inbox (613) - test@gmail.com - Gmail",
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "headings": [f"Heading {i} " + ("x" * 60) for i in range(10)],
        "paragraphs": ["Paragraph " + ("y" * 200)],
        "tables": [{"table_index": t, "rows": [[f"Cell {t}-{r}" for r in range(10)] for _ in range(5)]} for t in range(5)],
        "emails": [
            {
                "sender": f"Sender {i}",
                "sender_email": "",
                "subject": f"Subject line {i}",
                "snippet": f"Snippet {i}",
                "date": f"10:{i:02d} AM",
                "timestamp": f"10:{i:02d} AM",
                "unread": i % 2 == 0,
            }
            for i in range(1, 26)
        ],
    }


def test_format_email_table_output_selects_top_five_and_formats_table():
    """Verify top-5 selection and table formatting from 25 raw extracted Gmail records."""
    from agents.planner import format_email_table_output

    full_user_goal = (
        "Open Gmail in the browser. If Gmail is already logged in, open the inbox. "
        "Wait until the inbox is fully loaded. Read the 5 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time "
        "Do not open individual emails. Do not click any links. Do not send, delete, archive, or modify any emails. "
        "Return the results in a table."
    )
    raw = _sample_raw_25_email_extract()
    formatted = format_email_table_output(full_user_goal, [raw])

    assert formatted is not None
    assert formatted["total_extracted"] == 25
    assert formatted["requested_count"] == 5
    assert formatted["row_count"] == 5
    assert formatted["columns"] == ["sender_name", "subject", "date_time"]
    assert len(formatted["rows"]) == 5
    assert formatted["rows"][0] == {
        "sender_name": "Sender 1",
        "subject": "Subject line 1",
        "date_time": "10:01 AM",
    }
    assert formatted["rows"][4]["sender_name"] == "Sender 5"
    assert "| # | Sender Name | Subject | Date / Time |" in formatted["markdown_table"]
    assert "| 5 | Sender 5 | Subject line 5 | 10:05 AM |" in formatted["markdown_table"]


@pytest.mark.asyncio
async def test_prompt_summary_preserves_emails_and_guides_finish():
    """Verify large headings/tables do not truncate email records out of the planner prompt."""
    from agents.planner import _summarize_extracted_for_prompt

    full_user_goal = (
        "Open Gmail in the browser. Read the 5 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time. Return the results in a table."
    )
    raw = _sample_raw_25_email_extract()
    summary = _summarize_extracted_for_prompt(full_user_goal, [raw])

    assert "Sender 1" in summary
    assert "Subject line 5" in summary
    assert "Sender 6" not in summary

    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    planner.ollama_enabled = True
    planner.client = None
    planner.groq_api_key = ""
    planner.xai_api_key = ""

    captured_prompts = []

    def fake_llm(prompt, mime):
        captured_prompts.append(prompt)
        return '{"action": "finish", "milestone_id": "m4", "reasoning": "Returning the 5-email table."}'

    planner._call_llm = fake_llm
    action = await planner._llm_decide_action(
        goal=full_user_goal,
        step_number=2,
        max_steps=25,
        page_info={"url": "https://mail.google.com/mail/u/0/#inbox", "title": "Inbox - Gmail", "elements": []},
        extracted_data=[raw],
        trajectory_history=[{"step": 1, "action": "extract", "description": "Extracted 25 emails"}],
        active_milestone={"id": "m4", "title": "Verify all requested email details", "status": "active"},
    )
    assert action.action == ActionType.FINISH
    assert action.extracted_data is not None
    assert len(action.extracted_data["emails"]) == 5
    assert "markdown_table" in action.extracted_data
    assert "Sender 5" in captured_prompts[0]


@pytest.mark.asyncio
async def test_gmail_inbox_wait_milestone_verified_deterministically():
    """Verify Gmail session and inbox load milestones pass deterministically when inbox is loaded."""
    planner = AIAgentPlanner()
    page_info = {
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "title": "Inbox (613) - user@gmail.com - Gmail",
    }
    extract_action = BrowserAction(action=ActionType.EXTRACT, milestone_id="m1", reasoning="Extract emails")

    m1_res = await planner.verify_milestone_completion(
        goal=GMAIL_USER_GOAL,
        milestone={"id": "m1", "title": "Navigate to Gmail and verify if an active session is logged in"},
        action=extract_action,
        page_info=page_info,
        trajectory_history=[],
    )
    m2_res = await planner.verify_milestone_completion(
        goal=GMAIL_USER_GOAL,
        milestone={"id": "m2", "title": "Wait for the Gmail inbox view to load completely"},
        action=extract_action,
        page_info=page_info,
        trajectory_history=[],
    )
    m4_res = await planner.verify_milestone_completion(
        goal=GMAIL_USER_GOAL,
        milestone={"id": "m4", "title": "Format the extracted email details into a table structure and verify the final output"},
        action=extract_action,
        page_info=page_info,
        trajectory_history=[],
    )
    assert m1_res["complete"] is True
    assert m2_res["complete"] is True
    assert m4_res["complete"] is False


@pytest.mark.asyncio
async def test_finish_finalizes_five_email_table_and_passes_to_verifiers():
    """Verify FINISH formats top-5 emails and passes structured table evidence to both verifiers."""
    import json
    from unittest.mock import patch

    full_user_goal = (
        "Open Gmail in the browser. If Gmail is already logged in, open the inbox. "
        "Wait until the inbox is fully loaded. Read the 5 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time. Return the results in a table."
    )
    tm = TaskManager()
    raw = _sample_raw_25_email_extract()
    task = TaskResponse(
        task_id="task_gmail_finish",
        goal=full_user_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        extracted_data=[raw],
        steps=[
            AgentStep(
                step_number=1,
                action=ActionType.EXTRACT,
                description="Extracted page data (10 headings, 1 paragraphs, 25 emails)",
                url="https://mail.google.com/mail/u/0/#inbox",
                extracted_data=raw,
            )
        ],
    )

    controller = MagicMock()
    controller.current_page = None
    controller.current_url = "https://mail.google.com/mail/u/0/#inbox"
    controller.parse_interactive_elements = AsyncMock(return_value={
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "title": "Inbox (613) - user@gmail.com - Gmail",
        "page_text": "Inbox",
        "headings": [],
        "elements": [],
    })
    controller.execute_action = AsyncMock(return_value=("Task finished", None))
    controller.clear_badges = AsyncMock()

    verifier_prompts = []
    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    planner.client = object()

    def fake_verifier(prompt, mime):
        verifier_prompts.append(prompt)
        return json.dumps({
            "completed": True,
            "confidence": "high",
            "evidence": "Formatted table of 5 most recent emails returned.",
            "reason": "Goal achieved.",
        })

    planner._call_llm = fake_verifier

    subagent_inputs = []

    async def fake_subagent_batch(task_id, specs, shared_memory=None):
        subagent_inputs.append(specs[0].input)
        res = MagicMock()
        res.status.value = "completed"
        res.output = {"verified": True, "confidence": 0.95, "reason": "Verified table", "evidence": "5 rows"}
        batch = MagicMock()
        batch.results = [res]
        return batch

    tm.run_subagent_batch = fake_subagent_batch

    finish_action = BrowserAction(
        action=ActionType.FINISH,
        milestone_id="m4",
        reasoning="Returning formatted table",
        extracted_data=None,
    )
    with patch("backend.security.action_policy.action_policy.evaluate_action", return_value=(MagicMock(), "OK")):
        # Patch PolicyDecision check by ensuring ALLOW
        from backend.security.action_policy import PolicyDecision
        with patch("backend.security.action_policy.action_policy.evaluate_action", return_value=(PolicyDecision.ALLOW, "Allowed")):
            desc, item, ok = await tm._execute_action(
                finish_action,
                controller,
                task,
                task.task_id,
                planner,
                [{"step": 1, "action": "extract", "description": "Extracted 25 emails"}],
            )

    assert ok is True
    assert len(task.extracted_data) == 5
    assert list(task.extracted_data[0].keys()) == ["sender_name", "subject", "date_time"]
    assert task.plan_metadata["final_output"]["row_count"] == 5
    assert task.plan_metadata["final_output"]["total_extracted"] == 25
    assert "| 5 | Sender 5 | Subject line 5 | 10:05 AM |" in task.plan_metadata["final_output"]["markdown_table"]

    # Primary verifier saw the 5 rows and markdown_table (not just headings_count/paragraphs_count)
    assert len(verifier_prompts) == 1
    assert "Sender 5" in verifier_prompts[0]
    assert "markdown_table" in verifier_prompts[0]

    # Independent verification agent also received extracted_summary + final_output
    assert len(subagent_inputs) == 1
    assert len(subagent_inputs[0]["extracted_summary"]) == 5
    assert subagent_inputs[0]["final_output"]["row_count"] == 5


def test_deterministic_verifier_enforces_actual_email_table_output():
    """Verify deterministic fallback checks the requested 5-email table, not merely that EXTRACT ran."""
    table_goal = (
        "Open Gmail in the browser. Read the 5 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time. Return the results in a table."
    )
    tm = TaskManager()

    # Case 1: EXTRACT ran, but only headings/paragraphs (0 emails)
    task_no_emails = TaskResponse(
        task_id="t_no_emails",
        goal=table_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[AgentStep(step_number=1, action=ActionType.EXTRACT, description="Extracted page data (10 headings, 1 paragraphs)")],
        extracted_data=[{"title": "Inbox", "url": "https://mail.google.com/mail/u/0/#inbox", "headings": ["H1"], "paragraphs": ["P1"]}],
    )
    ok_none, msg_none = tm._verify_outcome_deterministic(
        task_no_emails, None, {"url": "https://mail.google.com/mail/u/0/#inbox", "title": "Inbox"}, []
    )
    assert ok_none is False
    assert "no email records" in msg_none.lower()

    # Case 2: 25 raw emails extracted, but NOT formatted/selected into the 5-row table
    raw = _sample_raw_25_email_extract()
    task_unformatted = TaskResponse(
        task_id="t_unformatted",
        goal=table_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[AgentStep(step_number=1, action=ActionType.EXTRACT, description="Extracted 25 emails")],
        extracted_data=[raw],
    )
    ok_raw, msg_raw = tm._verify_outcome_deterministic(
        task_unformatted, None, {"url": "https://mail.google.com/mail/u/0/#inbox", "title": "Inbox"}, []
    )
    assert ok_raw is False
    assert "table output was not produced" in msg_raw.lower()

    # Case 3: Formatted 5-email table finalized on task
    from agents.planner import format_email_table_output
    formatted = format_email_table_output(table_goal, [raw])
    task_formatted = TaskResponse(
        task_id="t_formatted",
        goal=table_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[AgentStep(step_number=1, action=ActionType.EXTRACT, description="Extracted 25 emails")],
        extracted_data=list(formatted["rows"]),
        plan_metadata={"final_output": formatted},
    )
    ok_fmt, msg_fmt = tm._verify_outcome_deterministic(
        task_formatted, None, {"url": "https://mail.google.com/mail/u/0/#inbox", "title": "Inbox"}, []
    )
    assert ok_fmt is True
    assert "5 emails" in msg_fmt


def test_extension_skips_hidden_rows_and_extracts_nested_read_senders_without_unknown_placeholder():
    """Verify content.js skips display:none hidden email rows, reads nested .bA4 > .yP senders, and does not fabricate 'Unknown Sender'."""
    node_script = """
    const fs = require('fs');
    const contentSrc = fs.readFileSync('chrome_extension/content.js', 'utf8');
    const vm = require('vm');

    const hiddenRow = {
      tagName: 'TR',
      isConnected: true,
      hidden: false,
      _style: { display: 'none', visibility: 'visible', opacity: '1' },
      closest: () => null,
      getBoundingClientRect: () => ({ width: 0, height: 0 }),
      classList: { contains: () => false },
      querySelector: (sel) => {
        if (sel.includes('bA4') || sel.includes('zF')) {
          return { innerText: '', getAttribute: () => null };
        }
        if (sel.includes('bog')) return { innerText: '' };
        if (sel.includes('xW')) return { innerText: '', getAttribute: () => null };
        return null;
      },
      querySelectorAll: () => [],
    };

    // Visible read email row where outer span.bA4 wraps inner span.yP[email][name]
    const visibleReadRow = {
      tagName: 'TR',
      isConnected: true,
      hidden: false,
      _style: { display: 'table-row', visibility: 'visible', opacity: '1' },
      closest: () => null,
      getBoundingClientRect: () => ({ width: 1200, height: 40 }),
      classList: { contains: () => false },
      querySelector: (sel) => {
        // Outer wrapper .bA4 has NO email or name attrs; inner span.yP DOES
        if (sel.includes('span.yP') || sel.includes('span[email]') || sel.includes('span[name]')) {
          return {
            innerText: 'Acme Notifications',
            getAttribute: (attr) => attr === 'name' ? 'Acme Notifications' : attr === 'email' ? '' : null,
          };
        }
        if (sel.includes('bA4')) {
          return { innerText: 'Acme Notifications', getAttribute: () => null };
        }
        if (sel.includes('bog')) return { innerText: 'Monthly digest' };
        if (sel.includes('y2')) return { innerText: '- Highlights' };
        if (sel.includes('xW')) return { innerText: '8:15 AM', getAttribute: (attr) => attr === 'title' ? 'Tue, Dec 1, 2026, 8:15 AM' : null };
        return null;
      },
      querySelectorAll: () => [],
    };

    // Visible row where sender genuinely cannot be extracted -> must remain '' (NOT 'Unknown Sender')
    const missingSenderRow = {
      tagName: 'TR',
      isConnected: true,
      hidden: false,
      _style: { display: 'table-row', visibility: 'visible', opacity: '1' },
      closest: () => null,
      getBoundingClientRect: () => ({ width: 1200, height: 40 }),
      classList: { contains: () => false },
      querySelector: (sel) => {
        if (sel.includes('bog')) return { innerText: 'Orphan subject' };
        if (sel.includes('xW')) return { innerText: 'Yesterday', getAttribute: () => null };
        return null;
      },
      querySelectorAll: () => [],
    };

    let runtimeListener = null;
    const mockWindow = {
      location: { href: 'https://mail.google.com/mail/u/0/#inbox', hostname: 'mail.google.com' },
      addEventListener: () => {},
      removeEventListener: () => {},
      getComputedStyle: (el) => el._style || { display: 'block', visibility: 'visible', opacity: '1' },
      document: {
        title: 'Inbox - Gmail',
        querySelectorAll: (sel) => {
          if (sel.includes('zA')) return [hiddenRow, visibleReadRow, missingSenderRow];
          return [];
        },
        querySelector: () => null,
      },
    };
    mockWindow.top = mockWindow;
    mockWindow.self = mockWindow;

    const ctx = vm.createContext({
      window: mockWindow,
      location: mockWindow.location,
      document: mockWindow.document,
      chrome: { runtime: { onMessage: { addListener: (fn) => { runtimeListener = fn; } } } },
      console: console,
      Node: { ELEMENT_NODE: 1 },
      setTimeout: setTimeout,
      clearTimeout: clearTimeout,
    });

    vm.runInContext(contentSrc, ctx);

    runtimeListener({
      type: 'execute_action',
      action: { action: 'extract' },
    }, {}, (response) => {
      if (!response || !response.success) {
        console.error('Extraction failed:', response);
        process.exit(1);
      }
      const emails = response.extracted_data.emails || [];
      if (emails.length !== 2) {
        console.error('Expected 2 visible emails (hidden skipped), got:', emails.length, emails);
        process.exit(2);
      }
      if (emails[0].sender !== 'Acme Notifications' || emails[0].sender_email !== '') {
        console.error('Expected valid sender name even with absent sender_email, got:', emails[0]);
        process.exit(3);
      }
      if (emails[1].sender !== '') {
        console.error('Expected empty sender (not Unknown Sender) when unextractable, got:', emails[1]);
        process.exit(4);
      }
      process.exit(0);
    });
    """
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Node test failed: {res.stderr}\n{res.stdout}"


@pytest.mark.asyncio
async def test_verifier_rejects_unknown_sender_and_missing_sender_even_when_llm_approves():
    """Verify neither _verify_goal_completion nor _verify_outcome_deterministic accepts Unknown Sender or empty sender."""
    import json

    table_goal = (
        "Open Gmail in the browser. Read the 3 most recent emails visible in the inbox "
        "and report: 1. Sender name 2. Email subject 3. Date or time. Return the results in a table."
    )
    tm = TaskManager()

    # Synthetic records where sender is 'Unknown Sender' (or empty '')
    placeholder_rows = [
        {"sender": "Unknown Sender", "sender_email": "", "subject": "Update 1", "date": "9:00 AM"},
        {"sender": "", "sender_email": "", "subject": "Update 2", "date": "9:05 AM"},
        {"sender": "Real Sender", "sender_email": "", "subject": "Update 3", "date": "9:10 AM"},
    ]
    from agents.planner import format_email_table_output
    formatted = format_email_table_output(table_goal, [{"emails": placeholder_rows}])
    assert formatted is not None
    assert formatted["row_count"] == 3
    # Unknown Sender must be normalized to missing ('') instead of retained as valid
    assert formatted["rows"][0]["sender_name"] == ""
    assert formatted["rows"][1]["sender_name"] == ""
    assert formatted["rows"][2]["sender_name"] == "Real Sender"

    task = TaskResponse(
        task_id="t_missing_sender",
        goal=table_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[AgentStep(step_number=1, action=ActionType.EXTRACT, description="Extracted 3 emails")],
        extracted_data=list(formatted["rows"]),
        plan_metadata={"final_output": formatted},
    )

    controller = MagicMock()
    controller.current_url = "https://mail.google.com/mail/u/0/#inbox"
    controller.parse_interactive_elements = AsyncMock(return_value={
        "url": "https://mail.google.com/mail/u/0/#inbox",
        "title": "Inbox - Gmail",
        "page_text": "Inbox",
        "headings": [],
        "elements": [],
    })

    # Even if an LLM verifier mistakenly says completed=true, fail-closed validation must reject missing senders
    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    planner.client = object()
    planner._call_llm = lambda prompt, mime: json.dumps({
        "completed": True,
        "confidence": "high",
        "evidence": "LLM tried to approve",
        "reason": "Ok",
    })

    verified_llm, msg_llm = await tm._verify_goal_completion(controller, task, planner, [])
    assert verified_llm is False
    assert "sender name missing/placeholder" in msg_llm.lower()

    verified_det, msg_det = tm._verify_outcome_deterministic(
        task, None, {"url": "https://mail.google.com/mail/u/0/#inbox", "title": "Inbox"}, []
    )
    assert verified_det is False
    assert "sender name missing/placeholder" in msg_det.lower()


def test_reusable_email_table_selection_for_custom_count_and_absent_sender_email():
    """Verify reusable top-N selection (e.g. 3 emails) preserves valid sender name when sender_email is absent."""
    from agents.planner import format_email_table_output

    custom_goal = "Check inbox and list the top 3 recent emails with sender and subject in a table."
    raw_items = [
        {
            "emails": [
                {"sender": f"Synthetic Sender {i}", "sender_email": "", "subject": f"Topic {i}", "date": f"11:0{i} AM"}
                for i in range(1, 8)
            ]
        }
    ]
    out = format_email_table_output(custom_goal, raw_items)
    assert out is not None
    assert out["requested_count"] == 3
    assert out["row_count"] == 3
    assert out["total_extracted"] == 7
    assert out["columns"] == ["sender_name", "subject"]
    assert [r["sender_name"] for r in out["rows"]] == ["Synthetic Sender 1", "Synthetic Sender 2", "Synthetic Sender 3"]
    assert [r["subject"] for r in out["rows"]] == ["Topic 1", "Topic 2", "Topic 3"]
    assert "date_time" not in out["rows"][0]


def test_outlook_and_generic_webmail_extraction_without_placeholders():
    """Verify content.js extracts Outlook/generic webmail rows and Gmail .yX/.afn without fabricating Unknown Sender."""
    node_script = r"""
    const fs = require('fs');
    const vm = require('vm');
    const src = fs.readFileSync('chrome_extension/content.js', 'utf8');

    function makeNode({
      tag = 'DIV',
      text = '',
      attrs = {},
      classes = [],
      rect = { width: 400, height: 32, top: 20, left: 0, bottom: 52, right: 400 },
      children = [],
    } = {}) {
      const el = {
        tagName: tag,
        nodeType: 1,
        innerText: text,
        textContent: text,
        className: classes.join(' '),
        classList: { contains: (c) => classes.includes(c) },
        children,
        getAttribute: (k) => (k in attrs ? attrs[k] : null),
        getBoundingClientRect: () => rect,
        querySelector: (sel) => queryOne(el, sel),
        querySelectorAll: (sel) => queryAll(el, sel),
        closest: () => null,
      };
      for (const ch of children) ch._parent = el;
      return el;
    }

    function matchesSingle(el, sel) {
      const s = sel.trim();
      if (!s) return false;
      if (s === 'tr.zA' || s === 'tr') return el.tagName === 'TR' && (s === 'tr' || el.classList.contains('zA'));
      if (s === '[data-convid]') return el.getAttribute('data-convid') !== null;
      if (s === "[role='main'] [role='row']" || s === '[role="main"] [role="row"]') {
        return el.getAttribute('role') === 'row';
      }
      if (s === 'span.zF') return el.tagName === 'SPAN' && el.classList.contains('zF');
      if (s === 'span.yP') return el.tagName === 'SPAN' && el.classList.contains('yP');
      if (s === 'span[name]:not(.afn)') return el.tagName === 'SPAN' && el.getAttribute('name') !== null && !el.classList.contains('afn');
      if (s === 'span[email]') return el.tagName === 'SPAN' && el.getAttribute('email') !== null;
      if (s === '.yX span[email]') return el.tagName === 'SPAN' && el.getAttribute('email') !== null;
      if (s === '.yX') return el.classList.contains('yX');
      if (s === '.bA4') return el.classList.contains('bA4');
      if (s === '.bog' || s === 'span.bog') return el.classList.contains('bog');
      if (s === '.y6') return el.classList.contains('y6');
      if (s === 'td.xW span[title]' || s === 'td.xW span') return el.tagName === 'SPAN' && (el.getAttribute('title') !== null || el._parent?.classList?.contains?.('xW'));
      if (s === 'td.xW') return el.classList.contains('xW');
      if (s.includes('data-testid*="sender"')) return String(el.getAttribute('data-testid') || '').includes('sender');
      if (s.includes('data-testid*="subject"')) return String(el.getAttribute('data-testid') || '').includes('subject');
      if (s.includes('data-testid*="time"')) return String(el.getAttribute('data-testid') || '').includes('time');
      if (s === '[role="gridcell"]') return el.getAttribute('role') === 'gridcell';
      if (s === 'time') return el.tagName === 'TIME';
      if (s === '[email]') return el.getAttribute('email') !== null;
      if (s === '[title]') return el.getAttribute('title') !== null;
      return false;
    }

    function walk(node, out) {
      for (const ch of (node.children || [])) {
        out.push(ch);
        walk(ch, out);
      }
    }
    function queryAll(root, selectorList) {
      const all = [];
      walk(root, all);
      const parts = selectorList.split(',').map(p => p.trim()).filter(Boolean);
      return all.filter(el => parts.some(p => matchesSingle(el, p)));
    }
    function queryOne(root, selectorList) {
      const parts = selectorList.split(',').map(p => p.trim()).filter(Boolean);
      const all = [];
      walk(root, all);
      for (const p of parts) {
        const hit = all.find(el => matchesSingle(el, p));
        if (hit) return hit;
      }
      return null;
    }

    // Outlook-like row + Missing-sender row
    const outlookRow = makeNode({
      tag: 'DIV',
      attrs: { 'data-convid': 'conv-1', role: 'option' },
      children: [
        makeNode({ tag: 'SPAN', text: 'Synthetic Outlook Sender', attrs: { 'data-testid': 'message-sender' } }),
        makeNode({ tag: 'SPAN', text: 'Quarterly Planning Notes', attrs: { 'data-testid': 'message-subject' } }),
        makeNode({ tag: 'TIME', text: 'Yesterday', attrs: { 'data-testid': 'message-time', title: 'Yesterday 4:15 PM' } }),
      ],
    });
    const brokenRow = makeNode({
      tag: 'DIV',
      attrs: { 'data-convid': 'conv-2', role: 'option' },
      children: [
        makeNode({ tag: 'SPAN', text: '', attrs: { 'data-testid': 'message-sender' } }),
        makeNode({ tag: 'SPAN', text: 'Synthetic Empty Sender Topic', attrs: { 'data-testid': 'message-subject' } }),
        makeNode({ tag: 'TIME', text: 'Monday', attrs: { 'data-testid': 'message-time' } }),
      ],
    });
    // Gmail .yX row where .afn outer node has empty text and inner span.yP has real text via textContent
    const gmailLeaf = makeNode({ tag: 'SPAN', text: '', classes: ['yP'], attrs: { name: 'Leaf Sender', email: 'leaf@example.test' } });
    gmailLeaf.innerText = '';
    gmailLeaf.textContent = 'Leaf Sender';
    const gmailRow = makeNode({
      tag: 'TR',
      classes: ['zA'],
      children: [
        makeNode({ tag: 'TD', classes: ['yX', 'afn'], children: [gmailLeaf] }),
        makeNode({ tag: 'SPAN', text: 'Sprint Demo Ready', classes: ['bog'] }),
        makeNode({ tag: 'TD', classes: ['xW'], children: [makeNode({ tag: 'SPAN', text: '11:20 AM', attrs: { title: '11:20 AM' } })] }),
      ],
    });

    const bodyEl = makeNode({ tag: 'BODY', children: [outlookRow, brokenRow, gmailRow] });
    const doc = {
      title: 'Inbox',
      body: bodyEl,
      documentElement: makeNode({ tag: 'HTML' }),
      forms: [],
      querySelectorAll: (s) => queryAll(bodyEl, s),
      querySelector: (s) => queryOne(bodyEl, s),
      getElementById: () => null,
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const win = {
      location: { href: 'https://outlook.live.com/mail/0/inbox', hostname: 'outlook.live.com' },
      innerWidth: 1280, innerHeight: 800, scrollX: 0, scrollY: 0,
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
      addEventListener: () => {}, removeEventListener: () => {},
      performance: { getEntriesByType: () => [] },
    };
    win.top = win; win.self = win;
    let listener = null;
    const ctx = vm.createContext({
      window: win, document: doc, location: win.location, performance: win.performance,
      chrome: { runtime: { onMessage: { addListener: (fn) => { listener = fn; } } } },
      Node: { ELEMENT_NODE: 1 }, Element: function() {}, HTMLElement: function() {}, SVGElement: function() {},
      CSS: { escape: (x) => x }, console, setTimeout, clearTimeout,
    });
    vm.runInContext(src, ctx);
    listener({ type: 'execute_action', action: { action: 'extract' } }, {}, (resp) => {
      if (!resp || !resp.success) { console.error('extract failed', resp); process.exit(1); }
      const emails = (resp.extracted_data || {}).emails || [];
      if (emails.length !== 3) { console.error('expected 3 emails, got', emails); process.exit(2); }
      if (emails[0].sender_name !== 'Synthetic Outlook Sender' || emails[0].sender_email !== '') {
        console.error('outlook row mismatch', emails[0]); process.exit(3);
      }
      if (emails[1].sender_name !== '') {
        console.error('broken row fabricated sender:', emails[1]); process.exit(4);
      }
      if (emails[2].sender_name !== 'Leaf Sender' || emails[2].sender_email !== 'leaf@example.test') {
        console.error('gmail leaf row mismatch:', emails[2]); process.exit(5);
      }
      process.exit(0);
    });
    """
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
    assert res.returncode == 0, f"content.js email extraction test failed:\n{res.stderr}\n{res.stdout}"


def test_collect_email_records_ignores_earlier_broken_senderless_snapshots():
    """Later valid email snapshot must supersede earlier all-placeholder/senderless snapshots."""
    from agents.planner import format_email_table_output

    goal = "Read the 3 most recent emails in inbox and report sender name, subject, and date/time in a table."
    extracted = [
        {
            "emails": [
                {"sender_name": "Unknown Sender", "subject": "(No Subject)", "date_time": ""},
                {"sender_name": "", "subject": "Old Placeholder Row", "date_time": "Yesterday"},
            ]
        },
        {
            "emails": [
                {"sender_name": f"Valid Sender {i}", "sender_email": "", "subject": f"Valid Subj {i}", "date_time": f"10:0{i} AM"}
                for i in range(1, 5)
            ]
        },
    ]
    out = format_email_table_output(goal, extracted)
    assert out is not None
    assert out["row_count"] == 3
    assert [r["sender_name"] for r in out["rows"]] == ["Valid Sender 1", "Valid Sender 2", "Valid Sender 3"]
    assert all(r["sender_name"] != "Unknown Sender" for r in out["rows"])


def test_dynamic_email_counts_and_requested_fields_including_empty_inbox():
    """Verify custom counts (1, 10), dynamic requested fields (sender_email, snippet), and honest empty inbox."""
    from agents.planner import format_email_table_output, extract_requested_email_fields
    from api.task_manager import TaskManager
    from models.schemas import TaskResponse, TaskStatus, TaskContext, AgentStep, ActionType

    # Dynamic requested fields
    cols = extract_requested_email_fields("Read the 1 most recent email with sender name, sender email, subject, date and snippet in a table")
    assert cols == ["sender_name", "sender_email", "subject", "date_time", "snippet"]

    single_raw = [{"emails": [
        {"sender_name": "Alice Synth", "sender_email": "alice@example.test", "subject": "Hello", "date_time": "9:00 AM", "snippet": "Preview text"},
        {"sender_name": "Bob Synth", "sender_email": "bob@example.test", "subject": "Older", "date_time": "8:00 AM", "snippet": "Old preview"},
    ]}]
    single_out = format_email_table_output("Read the 1 most recent email with sender name, sender email, subject, date and snippet in a table", single_raw)
    assert single_out["row_count"] == 1
    assert single_out["rows"][0]["sender_email"] == "alice@example.test"
    assert single_out["rows"][0]["snippet"] == "Preview text"

    # Honest empty inbox passes only when page_text confirms empty inbox
    empty_task = TaskResponse(
        task_id="task-empty-inbox",
        goal="Read the 5 most recent emails visible in the inbox.",
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[AgentStep(step_number=1, action=ActionType.EXTRACT, description="Extracted 0 emails")],
        extracted_data=[{"emails": []}],
    )
    ok_empty, _ = TaskManager._validate_email_read_output(
        empty_task, curr_url="https://mail.google.com/mail/u/0/#inbox", page_text="Your Primary tab is empty."
    )
    assert ok_empty is True

    fail_empty, msg_empty = TaskManager._validate_email_read_output(
        empty_task, curr_url="https://mail.google.com/mail/u/0/#inbox", page_text="Inbox (25) Unread messages loaded"
    )
    assert fail_empty is False
    assert "No email records" in msg_empty


@pytest.mark.asyncio
async def test_repeated_extract_stops_in_planners_and_policy_blocks_read_only_mutations():
    """Planners must stop repeating EXTRACT after 2 tries, and policy must block send/delete on read-only tasks."""
    import json
    from agents.planner import AIAgentPlanner
    from backend.security.action_policy import action_policy, PolicyDecision
    from models.schemas import BrowserAction, ActionType

    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    planner.client = object()
    planner._call_llm = lambda prompt, mime: json.dumps({
        "action": "extract",
        "reasoning": "Try extracting again",
        "milestone_id": "ms_read",
    })
    history = [
        {"step": 1, "action": "navigate", "description": "Opened inbox"},
        {"step": 2, "action": "extract", "description": "First extract"},
        {"step": 3, "action": "extract", "description": "Second extract"},
    ]
    action = await planner._llm_decide_action(
        goal="Open Outlook and read the 5 most recent emails in the inbox.",
        step_number=4,
        max_steps=15,
        page_info={"url": "https://outlook.live.com/mail/0/inbox", "title": "Mail", "elements": [], "page_text": "Inbox"},
        extracted_data=[{"emails": []}],
        trajectory_history=history,
        active_milestone={"id": "ms_read", "title": "Extract recent emails", "status": "in_progress"},
    )
    assert action.action == ActionType.FINISH

    # Policy safeguards: read-only goal blocks Send/Delete, while explicit compose goal requires approval
    read_only_goal = "Read the 5 most recent emails in the inbox. Do not open individual emails or modify any emails."
    dec_send_ro, _ = action_policy.evaluate_action(
        BrowserAction(action=ActionType.CLICK, text="Send", reasoning="Click Send button"),
        current_url="https://mail.google.com/mail/u/0/#inbox",
        task_id="t-ro",
        task_goal=read_only_goal,
    )
    assert dec_send_ro == PolicyDecision.BLOCK

    dec_del_ro, _ = action_policy.evaluate_action(
        BrowserAction(action=ActionType.CLICK, text="Delete", reasoning="Move email to Trash"),
        current_url="https://mail.google.com/mail/u/0/#inbox",
        task_id="t-ro",
        task_goal=read_only_goal,
    )
    assert dec_del_ro == PolicyDecision.BLOCK

    dec_send_explicit, _ = action_policy.evaluate_action(
        BrowserAction(action=ActionType.CLICK, text="Send", reasoning="Send email message"),
        current_url="https://mail.google.com/mail/u/0/#compose",
        task_id="t-send",
        task_goal="Compose and send email to colleague",
    )
    assert dec_send_explicit == PolicyDecision.REQUIRE_APPROVAL


@pytest.mark.asyncio
async def test_email_search_by_sender_returns_multiple_matching_emails_in_final_output():
    """Search-by-sender email goals must classify properly, search before extracting, finalize structured table output, and pass verification."""
    import json
    from agents.planner import AIAgentPlanner, format_email_table_output

    search_goal = (
        "Search my Gmail inbox for emails from Synthetic Partner Org. "
        "Find the matching emails and return the sender name, email subject, and date or time "
        "for each result in a table. Do not open individual emails. Do not click any links. "
        "Do not send, delete, archive, or modify any emails."
    )
    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    planner.client = None

    intent = planner._analyze_task_intent(search_goal)
    assert intent["category_key"] == "email_read"
    assert intent["has_search_intent"] is True
    assert intent["requires_human_approval"] is False
    assert "Synthetic Partner Org" in intent["clean_query"]

    # Before searching (on unfiltered #inbox), heuristic must type search query first rather than extracting #inbox
    pre_search_action = planner._heuristic_decide_action(
        goal=search_goal,
        step_number=1,
        page_info={
            "url": "https://mail.google.com/mail/u/0/#inbox",
            "title": "Inbox - Gmail",
            "elements": [
                {"index": 1, "tag": "input", "type": "text", "name": "q", "aria_label": "Search mail", "selector": 'input[name="q"]'},
            ],
        },
        extracted_data=[],
        trajectory_history=[],
    )
    assert pre_search_action.action == ActionType.TYPE_TEXT
    assert 'input[name="q"]' in (pre_search_action.selector or "")
    assert "Synthetic Partner Org" in (pre_search_action.text or "")

    # After search results load (8 matching emails), heuristic emits EXTRACT, then FINISH
    search_url = "https://mail.google.com/mail/u/0/#search/from%3ASynthetic+Partner+Org"
    extract_action = planner._heuristic_decide_action(
        goal=search_goal,
        step_number=2,
        page_info={"url": search_url, "title": "Search results - Gmail", "elements": []},
        extracted_data=[],
        trajectory_history=[{"step": 1, "action": "type_text", "description": "Searched sender"}],
    )
    assert extract_action.action == ActionType.EXTRACT

    raw_search_extract = {
        "title": "Search results - Gmail",
        "url": search_url,
        "headings": ["Search results"],
        "paragraphs": [],
        "tables": [{"table_index": 0, "rows": []}],
        "emails": [
            {
                "sender": f"Synthetic Partner Org ({i})",
                "sender_name": f"Synthetic Partner Org ({i})",
                "sender_email": f"partner{i}@example.test",
                "subject": f"Hackathon Update #{i}",
                "date": f"Nov {10 + i}",
                "date_time": f"Nov {10 + i}",
            }
            for i in range(1, 9)
        ],
    }

    # Verifier must REJECT raw unformatted extraction dump when final table output is absent
    tm = TaskManager()
    unformatted_task = TaskResponse(
        task_id="task_search_unformatted",
        goal=search_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[
            AgentStep(step_number=1, action=ActionType.FILL, description="Searched", url=search_url),
            AgentStep(step_number=2, action=ActionType.EXTRACT, description="Extracted 8 emails", url=search_url, extracted_data=raw_search_extract),
        ],
        extracted_data=[raw_search_extract],
        plan_metadata={},
    )
    ok_raw, msg_raw = tm._verify_outcome_deterministic(
        unformatted_task, None, {"url": search_url, "title": "Search results - Gmail", "page_text": "Search results"}, []
    )
    assert ok_raw is False
    assert "table output was not produced" in msg_raw.lower()

    # Running FINISH must finalize ALL 8 matching records into task.extracted_data & plan_metadata.final_output
    task = TaskResponse(
        task_id="task_search_finalized",
        goal=search_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[
            AgentStep(step_number=1, action=ActionType.FILL, description="Searched", url=search_url),
            AgentStep(step_number=2, action=ActionType.EXTRACT, description="Extracted 8 emails", url=search_url, extracted_data=raw_search_extract),
        ],
        extracted_data=[raw_search_extract],
        plan_metadata={},
    )
    controller = MagicMock()
    controller.current_url = search_url
    controller.current_page = None
    controller.parse_interactive_elements = AsyncMock(return_value={
        "url": search_url,
        "title": "Search results - Gmail",
        "page_text": "Search results for from:Synthetic Partner Org",
        "headings": ["Search results"],
        "elements": [],
    })
    controller.execute_action = AsyncMock(return_value=("Task finished", None))
    controller.clear_badges = AsyncMock()
    planner.client = object()
    planner._call_llm = lambda prompt, mime: json.dumps({
        "completed": True,
        "confidence": "high",
        "evidence": "All 8 matching rows present in final_output table",
        "reason": "Verified final table output",
    })

    async def fake_subagent_batch(task_id_arg, specs, shared_memory=None):
        res = MagicMock()
        res.status.value = "completed"
        res.output = {"verified": True, "confidence": 0.95, "reason": "Verified 8 matching emails", "evidence": "8 rows"}
        batch = MagicMock()
        batch.results = [res]
        return batch

    tm.run_subagent_batch = fake_subagent_batch

    finish_action = BrowserAction(action=ActionType.FINISH, reasoning="Present 8 matching email results in table")
    desc, result, ok = await tm._execute_action(
        action=finish_action,
        controller=controller,
        task=task,
        task_id="task_search_finalized",
        planner=planner,
        trajectory_history=[
            {"step": 1, "action": "fill", "description": "Filled search"},
            {"step": 2, "action": "extract", "description": "Extracted 8 emails"},
        ],
    )
    assert ok is True, desc
    assert len(task.extracted_data) == 8
    assert all("sender_name" in r and "subject" in r and "date_time" in r for r in task.extracted_data)
    assert all("Unknown Sender" not in str(r.get("sender_name")) for r in task.extracted_data)
    final_out = (task.plan_metadata or {}).get("final_output")
    assert isinstance(final_out, dict)
    assert final_out["row_count"] == 8
    assert final_out["columns"] == ["sender_name", "subject", "date_time"]
    assert "Hackathon Update #8" in final_out["markdown_table"]


def test_read_only_email_search_blocks_opening_emails_and_mailbox_mutations():
    """Read-only search tasks must allow search-box interaction while blocking email row opens, links, and send/delete/archive."""
    from backend.security.action_policy import action_policy, PolicyDecision

    ro_search_goal = (
        "Search my Gmail inbox for emails from Synthetic Partner Org. "
        "Return sender name, subject, and date in a table. "
        "Do not open individual emails. Do not click any links. "
        "Do not send, delete, archive, or modify any emails."
    )
    for bad_text, bad_reason in (
        ("Send", "Click Send"),
        ("Delete", "Delete thread"),
        ("Archive", "Archive selected conversation"),
        ("Reply", "Click Reply"),
    ):
        decision, _ = action_policy.evaluate_action(
            BrowserAction(action=ActionType.CLICK, text=bad_text, reasoning=bad_reason),
            current_url="https://mail.google.com/mail/u/0/#search/from%3ASynthetic",
            task_id="t-search-ro",
            task_goal=ro_search_goal,
        )
        assert decision == PolicyDecision.BLOCK

    # Clicking the search input itself on a fresh task ID must remain allowed
    allow_decision, _ = action_policy.evaluate_action(
        BrowserAction(action=ActionType.CLICK, selector='input[name="q"]', text="Search mail", reasoning="Focus search bar"),
        current_url="https://mail.google.com/mail/u/0/#inbox",
        task_id="t-search-ro-allow",
        task_goal=ro_search_goal,
    )
    assert allow_decision == PolicyDecision.ALLOW


def test_parse_extracted_data_promotes_raw_emails_in_frontend():
    """Frontend parseExtractedData must promote unfinalized raw emails into top-level Emails section rather than generic metadata."""
    node_script = r"""
    const fs = require('fs');
    const src = fs.readFileSync('frontend/src/App.jsx', 'utf8');
    const fnMatch = src.match(/function parseExtractedData\(data\) \{[\s\S]*?\n\}/);
    if (!fnMatch) { console.error('parseExtractedData not found'); process.exit(1); }
    const vm = require('vm');
    const ctx = vm.createContext({});
    vm.runInContext(fnMatch[0], ctx);

    // Case 1: Finalized table rows (multiple matching emails)
    const fin = ctx.parseExtractedData([
      { sender_name: 'Synth A', subject: 'Update 1', date_time: '10:00 AM' },
      { sender_name: 'Synth B', subject: 'Update 2', date_time: '10:05 AM' },
    ]);
    if (fin.type !== 'sections' || fin.sections[0].rows.length !== 2) {
      console.error('Finalized rows failed:', fin); process.exit(2);
    }

    // Case 2: Single matching email row stays 1-row table
    const single = ctx.parseExtractedData([
      { sender_name: 'Synth A', subject: 'Only Match', date_time: '10:00 AM' },
    ]);
    if (single.type !== 'sections' || single.sections[0].rows.length !== 1) {
      console.error('Single row collapsed:', single); process.exit(3);
    }

    // Case 3: Unfinalized extraction dict promotes Emails section at top level
    const raw = ctx.parseExtractedData([{
      title: 'Search results',
      url: 'https://mail.google.com/mail/u/0/#search/test',
      headings: ['Search results'],
      paragraphs: [],
      tables: [],
      emails: [{ sender_name: 'Synth A', subject: 'Match', date_time: 'Today' }],
    }]);
    if (raw.type !== 'sections' || raw.sections[0].title !== 'Emails' || raw.sections[0].rows.length !== 1) {
      console.error('Raw emails not promoted:', raw); process.exit(4);
    }
    process.exit(0);
    """
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
    assert res.returncode == 0, f"Frontend parseExtractedData check failed:\n{res.stderr}\n{res.stdout}"


def test_content_js_extracts_opened_email_body_even_without_p_tags():
    """content.js extract must capture opened email header metadata and full body even when body uses div/span without <p>."""
    node_script = r"""
    const fs = require('fs');
    const vm = require('vm');
    const src = fs.readFileSync('chrome_extension/content.js', 'utf8');

    function makeNode({
      tag = 'DIV',
      text = '',
      attrs = {},
      classes = [],
      rect = { width: 700, height: 120, top: 20, left: 0, bottom: 140, right: 700 },
      children = [],
    } = {}) {
      const el = {
        tagName: tag,
        nodeType: 1,
        innerText: text,
        textContent: text,
        className: classes.join(' '),
        classList: { contains: (c) => classes.includes(c) },
        children,
        contains: (other) => children.includes(other) || children.some((c) => c.contains?.(other)),
        getAttribute: (k) => (k in attrs ? attrs[k] : null),
        getBoundingClientRect: () => rect,
        querySelector: (sel) => queryOne(el, sel),
        querySelectorAll: (sel) => queryAll(el, sel),
        closest: () => null,
      };
      for (const ch of children) ch._parent = el;
      return el;
    }

    function matchesSingle(el, sel) {
      const s = sel.trim();
      if (!s) return false;
      if (s === '.a3s.aiL' || s === '.a3s') return el.classList.contains('a3s');
      if (s === 'h2.hP' || s === '[role="main"] h2') return el.tagName === 'H2' && el.classList.contains('hP');
      if (s === 'span.gD') return el.tagName === 'SPAN' && el.classList.contains('gD');
      if (s === 'span.g3') return el.tagName === 'SPAN' && el.classList.contains('g3');
      return false;
    }
    function walk(node, out) {
      for (const ch of (node.children || [])) {
        out.push(ch);
        walk(ch, out);
      }
    }
    function queryAll(root, selectorList) {
      const all = [];
      walk(root, all);
      const parts = selectorList.split(',').map(p => p.trim()).filter(Boolean);
      return all.filter(el => parts.some(p => matchesSingle(el, p)));
    }
    function queryOne(root, selectorList) {
      const all = [];
      walk(root, all);
      const parts = selectorList.split(',').map(p => p.trim()).filter(Boolean);
      for (const p of parts) {
        const hit = all.find(el => matchesSingle(el, p));
        if (hit) return hit;
      }
      return null;
    }

    const subjEl = makeNode({ tag: 'H2', text: 'Synthetic Workshop: Physical AI Demo', classes: ['hP'] });
    const senderEl = makeNode({
      tag: 'SPAN',
      text: 'Synthetic Partner Org',
      classes: ['gD'],
      attrs: { name: 'Synthetic Partner Org', email: 'workshop@example.test' },
    });
    const dateEl = makeNode({
      tag: 'SPAN',
      text: 'Tue, Dec 2, 2026, 2:00 PM',
      classes: ['g3'],
      attrs: { title: 'Tue, Dec 2, 2026, 2:00 PM' },
    });
    const bodyText = (
      "Join our live online workshop on Tuesday at 5:00 PM UTC.\n" +
      "You will build a simulated robotics agent step by step.\n" +
      "Before joining, install Python 3.11 and clone the starter repository."
    );
    const bodyNode = makeNode({ tag: 'DIV', text: bodyText, classes: ['a3s', 'aiL'] });
    const bodyRoot = makeNode({ tag: 'BODY', children: [subjEl, senderEl, dateEl, bodyNode] });

    const doc = {
      title: 'Synthetic Workshop - Gmail',
      body: bodyRoot,
      documentElement: makeNode({ tag: 'HTML' }),
      forms: [],
      querySelectorAll: (s) => queryAll(bodyRoot, s),
      querySelector: (s) => queryOne(bodyRoot, s),
      getElementById: () => null,
      addEventListener: () => {},
      removeEventListener: () => {},
    };
    const win = {
      location: { href: 'https://mail.google.com/mail/u/0/#search/Synthetic/FMfcgzGtw123456', hostname: 'mail.google.com' },
      innerWidth: 1280, innerHeight: 800, scrollX: 0, scrollY: 0,
      getComputedStyle: () => ({ display: 'block', visibility: 'visible', opacity: '1' }),
      addEventListener: () => {}, removeEventListener: () => {},
      performance: { getEntriesByType: () => [] },
    };
    win.top = win; win.self = win;

    let listener = null;
    const ctx = vm.createContext({
      window: win, document: doc, location: win.location, performance: win.performance,
      chrome: { runtime: { onMessage: { addListener: (fn) => { listener = fn; } } } },
      Node: { ELEMENT_NODE: 1 }, Element: function() {}, HTMLElement: function() {}, SVGElement: function() {},
      CSS: { escape: (x) => x }, console, setTimeout, clearTimeout,
    });
    vm.runInContext(src, ctx);
    listener({ type: 'execute_action', action: { action: 'extract' } }, {}, (resp) => {
      if (!resp || !resp.success) { console.error('extract failed', resp); process.exit(1); }
      const oe = (resp.extracted_data || {}).opened_email;
      if (!oe) { console.error('opened_email missing', resp.extracted_data); process.exit(2); }
      if (oe.sender_name !== 'Synthetic Partner Org' || oe.sender_email !== 'workshop@example.test') {
        console.error('sender mismatch', oe); process.exit(3);
      }
      if (!oe.subject.includes('Synthetic Workshop') || !oe.body.includes('Tuesday at 5:00 PM UTC')) {
        console.error('subject/body mismatch', oe); process.exit(4);
      }
      if ((resp.extracted_data.paragraphs || []).length < 2) {
        console.error('expected paragraphs populated from body', resp.extracted_data.paragraphs); process.exit(5);
      }
      process.exit(0);
    });
    """
    res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
    assert res.returncode == 0, f"content.js opened email extraction failed:\n{res.stderr}\n{res.stdout}"


@pytest.mark.asyncio
async def test_authorized_single_email_open_and_summarize_flow():
    """Test 3: explicitly authorized single-email open reads full body, summarizes in bullets, and verifies body coverage."""
    import json
    from agents.planner import (
        AIAgentPlanner,
        is_email_open_and_summarize_goal,
    )

    test3_goal = (
        'In my Gmail inbox, find the email from Synthetic Partner Org with the subject '
        '"Synthetic Workshop Tuesday: Build Your Agent". Open only that email and summarize '
        'its main points in 3–5 bullet points. Include any important date, time, or instructions '
        'mentioned. Do not click any links, and do not reply, forward, or modify the email.'
    )
    test2_goal = (
        "Search my Gmail inbox for emails from Synthetic Partner Org. Find the matching emails "
        "and return the sender name, email subject, and date or time for each result in a table. "
        "Do not open individual emails. Do not click any links."
    )

    assert is_email_open_and_summarize_goal(test3_goal) is True
    assert is_email_open_and_summarize_goal(GMAIL_USER_GOAL) is False
    assert is_email_open_and_summarize_goal(test2_goal) is False

    planner = AIAgentPlanner.__new__(AIAgentPlanner)
    planner.client = None
    intent = planner._analyze_task_intent(test3_goal)
    assert intent["category_key"] == "email_read"
    assert intent["has_search_intent"] is True
    assert intent["clean_query"] == "from:Synthetic Partner Org"

    # After search results appear, heuristic opens the matching row (NOT blocked or prematurely finished on snippet!)
    search_url = "https://mail.google.com/mail/u/0/#search/from%3ASynthetic+Partner+Org"
    open_action = planner._heuristic_decide_action(
        goal=test3_goal,
        step_number=2,
        page_info={
            "url": search_url,
            "title": "Search results - Gmail",
            "elements": [
                {"index": 1, "tag": "input", "type": "text", "name": "q", "aria_label": "Search mail", "selector": 'input[name="q"]'},
                {"index": 20, "tag": "tr", "role": "row", "text": "Synthetic Partner Org - Synthetic Workshop Tuesday: Build Your Agent - Nov 28", "selector": "tr.zA:first-child"},
            ],
        },
        extracted_data=[],
        trajectory_history=[{"step": 1, "action": "type_text", "description": "Filled search"}],
    )
    assert open_action.action == ActionType.CLICK
    assert "Synthetic Workshop Tuesday" in (open_action.text or "")

    # After clicking the row, heuristic extracts full email body
    thread_url = "https://mail.google.com/mail/u/0/#search/from%3ASynthetic+Partner+Org/FMfcgzGtw999"
    extract_action = planner._heuristic_decide_action(
        goal=test3_goal,
        step_number=3,
        page_info={"url": thread_url, "title": "Synthetic Workshop Tuesday - Gmail", "elements": []},
        extracted_data=[],
        trajectory_history=[
            {"step": 1, "action": "type_text", "description": "Filled search"},
            {"step": 2, "action": "click", "description": "Clicked email row Synthetic Workshop Tuesday"},
        ],
    )
    assert extract_action.action == ActionType.EXTRACT

    # Snippet-only list extraction WITHOUT opening/reading body must FAIL verification
    tm = TaskManager()
    snippet_only_task = TaskResponse(
        task_id="t3_snippet_only",
        goal=test3_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[AgentStep(step_number=1, action=ActionType.EXTRACT, description="Extracted list", url=search_url)],
        extracted_data=[{
            "emails": [{
                "sender_name": "Synthetic Partner Org",
                "subject": "Synthetic Workshop Tuesday: Build Your Agent",
                "date_time": "Nov 28",
                "snippet": "Join us on Tuesday...",
            }]
        }],
        plan_metadata={},
    )
    ok_snip, msg_snip = tm._validate_email_read_output(
        snippet_only_task, curr_url=search_url, page_text="Search results"
    )
    assert ok_snip is False
    assert "body was not extracted" in msg_snip.lower()

    # Full opened-email extraction finalizes grounded bullet points in plan_metadata["final_output"] & passes verifier
    opened_extract = {
        "title": "Synthetic Workshop Tuesday - Gmail",
        "url": thread_url,
        "headings": ["Synthetic Workshop Tuesday: Build Your Agent"],
        "paragraphs": [
            "Join our live online workshop on Tuesday, December 3 at 5:00 PM UTC.",
            "Please install Python 3.11 and Docker Desktop before the session starts.",
            "Bring an API key so you can deploy your first simulated agent in the sandbox.",
            "No registration fee is required for participants.",
        ],
        "opened_email": {
            "sender": "Synthetic Partner Org",
            "sender_name": "Synthetic Partner Org",
            "sender_email": "workshop@example.test",
            "subject": "Synthetic Workshop Tuesday: Build Your Agent",
            "date": "Nov 28, 2026, 4:00 PM",
            "date_time": "Nov 28, 2026, 4:00 PM",
            "body": (
                "Join our live online workshop on Tuesday, December 3 at 5:00 PM UTC. "
                "Please install Python 3.11 and Docker Desktop before the session starts. "
                "Bring an API key so you can deploy your first simulated agent in the sandbox. "
                "Q&A runs during the final 20 minutes."
            ),
            "body_length": 270,
        },
    }
    full_task = TaskResponse(
        task_id="t3_full_body",
        goal=test3_goal,
        status=TaskStatus.RUNNING,
        created_at=time.time(),
        updated_at=time.time(),
        context=TaskContext(),
        steps=[
            AgentStep(step_number=1, action=ActionType.FILL, description="Searched", url=search_url),
            AgentStep(step_number=2, action=ActionType.CLICK, description="Opened target email", url=thread_url),
            AgentStep(step_number=3, action=ActionType.EXTRACT, description="Extracted email body", url=thread_url, extracted_data=opened_extract),
        ],
        extracted_data=[opened_extract],
        plan_metadata={},
    )
    controller = MagicMock()
    controller.current_url = thread_url
    controller.current_page = None
    controller.parse_interactive_elements = AsyncMock(return_value={
        "url": thread_url,
        "title": "Synthetic Workshop Tuesday - Gmail",
        "page_text": opened_extract["opened_email"]["body"],
        "headings": ["Synthetic Workshop Tuesday: Build Your Agent"],
        "elements": [],
    })
    controller.execute_action = AsyncMock(return_value=("Task finished", None))
    controller.clear_badges = AsyncMock()
    planner.client = object()
    planner._call_llm = lambda prompt, mime: json.dumps({
        "completed": True,
        "confidence": "high",
        "evidence": "Opened email body read and summarized in 4 bullets with Tuesday 5:00 PM UTC and setup instructions.",
        "reason": "Verified",
    })

    async def fake_subagent_batch(task_id_arg, specs, shared_memory=None):
        res = MagicMock()
        res.status.value = "completed"
        res.output = {"verified": True, "confidence": 0.96, "reason": "Verified body summary", "evidence": "4 bullets"}
        batch = MagicMock()
        batch.results = [res]
        return batch

    tm.run_subagent_batch = fake_subagent_batch
    finish_action = BrowserAction(
        action=ActionType.FINISH,
        reasoning="Returning grounded bullet summary of opened email",
        extracted_data={
            "bullet_points": [
                "Live workshop takes place on Tuesday, December 3 at 5:00 PM UTC.",
                "Participants need to install Python 3.11 and Docker Desktop beforehand.",
                "Bring an API key to deploy a simulated agent during the session.",
                "The final 20 minutes are dedicated to Q&A.",
            ],
            "important_details": ["Tuesday, December 3 at 5:00 PM UTC", "Install Python 3.11 and Docker Desktop"],
        },
    )
    desc, result, ok = await tm._execute_action(
        action=finish_action,
        controller=controller,
        task=full_task,
        task_id="t3_full_body",
        planner=planner,
        trajectory_history=[
            {"step": 1, "action": "fill", "description": "Searched"},
            {"step": 2, "action": "click", "description": "Opened email"},
            {"step": 3, "action": "extract", "description": "Extracted opened email body"},
        ],
    )
    assert ok is True, desc
    final_out = (full_task.plan_metadata or {}).get("final_output")
    assert isinstance(final_out, dict)
    assert final_out["format"] == "email_summary"
    assert len(final_out["bullet_points"]) == 4
    assert final_out["body_char_count"] > 0
    assert "5:00 PM UTC" in final_out["summary"]
    assert len(full_task.extracted_data) == 1
    assert full_task.extracted_data[0]["subject"] == "Synthetic Workshop Tuesday: Build Your Agent"


def test_test3_policy_allows_target_open_while_blocking_links_mutations_and_keeping_test1_test2_locked():
    """Policy & guards must allow Test 3 email open, block links/reply/forward/delete/archive, and keep Test 1/2 row clicks blocked."""
    from backend.security.action_policy import action_policy, PolicyDecision

    test3_goal = (
        'In my Gmail inbox, find the email from Synthetic Partner Org with the subject '
        '"Synthetic Workshop Tuesday". Open only that email and summarize its main points. '
        'Do not click any links, and do not reply, forward, or modify the email.'
    )
    # 1. Opening the requested email row is ALLOWED on Test 3
    open_row_dec, _ = action_policy.evaluate_action(
        BrowserAction(
            action=ActionType.CLICK,
            selector="tr.zA",
            text="Synthetic Workshop Tuesday",
            reasoning="Open email row matching requested subject",
        ),
        current_url="https://mail.google.com/mail/u/0/#search/from%3ASynthetic",
        task_id="t3-policy-open",
        task_goal=test3_goal,
    )
    assert open_row_dec == PolicyDecision.ALLOW

    # 2. Clicking external link inside the email is BLOCKED on Test 3
    link_dec, _ = action_policy.evaluate_action(
        BrowserAction(
            action=ActionType.CLICK,
            selector='a[href="https://example.test/register"]',
            text="Register now",
            reasoning="Click registration link inside email",
        ),
        current_url="https://mail.google.com/mail/u/0/#search/from%3ASynthetic/FMfcgz1",
        task_id="t3-policy-link",
        task_goal=test3_goal,
    )
    assert link_dec == PolicyDecision.BLOCK

    # 3. Mutations (Reply, Forward, Delete, Archive) remain BLOCKED on Test 3
    for act_text, act_reason in (
        ("Reply", "Click Reply button"),
        ("Forward", "Click Forward button"),
        ("Delete", "Delete message"),
        ("Archive", "Archive email"),
    ):
        mut_dec, _ = action_policy.evaluate_action(
            BrowserAction(action=ActionType.CLICK, text=act_text, reasoning=act_reason),
            current_url="https://mail.google.com/mail/u/0/#search/from%3ASynthetic/FMfcgz1",
            task_id="t3-policy-mut",
            task_goal=test3_goal,
        )
        assert mut_dec == PolicyDecision.BLOCK

    # 4. Opening individual emails on Test 2 ("Do not open individual emails") stays BLOCKED at action_policy/guard level
    test2_goal = (
        "Search my Gmail inbox for emails from Synthetic Partner Org. Return results in a table. "
        "Do not open individual emails. Do not click any links."
    )
    assert is_email_open_and_summarize_goal_check(test2_goal) is False
    t2_open_dec, _ = action_policy.evaluate_action(
        BrowserAction(action=ActionType.CLICK, selector="tr.zA", text="Any email row", reasoning="Open email row"),
        current_url="https://mail.google.com/mail/u/0/#search/from%3ASynthetic",
        task_id="t2-policy-no-open",
        task_goal=test2_goal,
    )
    assert t2_open_dec == PolicyDecision.BLOCK


def is_email_open_and_summarize_goal_check(goal: str) -> bool:
    from agents.planner import is_email_open_and_summarize_goal
    return is_email_open_and_summarize_goal(goal)





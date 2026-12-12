"""PLAN.md generation, structural validation, and downstream usability parsing (Phase C)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class PlanValidationError(ValueError):
    """Raised when a generated PLAN.md fails structural validation."""
    pass


# Trailing "(Agent: <id>)" annotation on a milestone title — metadata, not title text.
_MILESTONE_AGENT_ANNOTATION_RE = re.compile(r"\(\s*(?:Agent|agent)\s*:\s*([^)]+)\)")
_MILESTONE_SKILLS_ANNOTATION_RE = re.compile(r"\(\s*(?:Skills?|skills?)\s*:\s*([^)]+)\)")


PLAN_GENERATION_INSTRUCTIONS = (
    "When generating or updating the project playbook, you MUST strictly structure and author all three mandatory playbook files in `.sync/playbook/`:\n\n"
    "1. `.sync/playbook/ARCHITECTURE.md` (Grounds system architecture, tech stack, directory structure, module boundaries, backend/data specifications):\n"
    "   # Architecture Specification: <project-name>\n"
    "   ## System Architecture\n"
    "   <overview of components, system boundaries, and architectural patterns>\n"
    "   ## Tech Stack & Dependencies\n"
    "   Explicitly specify runtime stack, frameworks, database, and all third-party dependencies.\n"
    "   ## Directory & Module Structure\n"
    "   Define exact directory tree layout, module boundaries, and file responsibilities.\n"
    "   ## Data & Interface Contracts\n"
    "   Specify API routes, data structures, and contract hooks.\n\n"
    "2. `.sync/playbook/DESIGN.md` (Grounds UI/UX design, visual themes, color palette, component hierarchy, interaction models, and accessibility):\n"
    "   # Design Specification: <project-name>\n"
    "   ## UI/UX Design & Theme\n"
    "   Visual aesthetic, styling guidelines, color palette variables/tokens, typography.\n"
    "   ## Component Hierarchy & Layout\n"
    "   Grid/Flex layout, container structure, class naming conventions, and DOM hooks (#display, .btn-digit, .btn-op).\n"
    "   ## Interaction & States\n"
    "   User interaction flows, hover/active/error states, transitions, accessibility (ARIA).\n\n"
    "3. `.sync/playbook/PLAN.md` (Grounds project phases, milestones, roadmap, work order specifications, and acceptance gates):\n"
    "   # Project Plan: <project-name>\n\n"
    "   ## Current Architecture\n"
    "   <overview of system components, boundaries, and dependencies>\n"
    "   Stack & Dependencies: Explicitly specify runtime stack and all third-party dependencies.\n\n"
    "   ## Milestones & Roadmap\n"
    "   - [ ] Milestone 1: <Milestone Name> (Agent: <codex|gemini|gemma|local-llm>)\n"
    "     - [ ] Task 1.1: <actionable task description>\n"
    "     - [ ] Task 1.2: <actionable task description>\n"
    "   - [ ] Milestone 2: <Milestone Name> (Agent: <codex|gemini|gemma|local-llm>)\n"
    "     - [ ] Task 2.1: <actionable task description>\n\n"
    "Structural requirements:\n"
    "1. Top-level '# ' heading must contain 'Plan' (e.g. '# Project Plan: <name>').\n"
    "2. Must include a '## Current Architecture' (or '## Architecture') section.\n"
    "3. Must include a '## Milestones & Roadmap' (or '## Roadmap') section.\n"
    "4. Milestones and tasks must use markdown checklist syntax ('- [ ]' or '- [x]').\n"
    "5. Specialist Agent Assignment: As Senior Architect, you decide the best specialist agent for each milestone:\n"
    "   - `(Agent: codex)` (Role: backend): Backend implementation, algorithms, modules, and unit tests.\n"
    "   - `(Agent: gemini)` (Role: frontend): Web views, UI components, HTML/CSS/templates, frontend client state.\n"
    "   - `(Agent: gemma)` (Role: qa): Test suite execution, verification, coverage analysis, and quality audits.\n"
    "   - `(Agent: local-llm)` (Role: gitops): Release commits, version bumping, changelog updates, and git hygiene.\n"
    "   Specialist agents autonomously acquire optimum procedural skills directly from their dedicated role libraries (e.g. ~/.stackmindcli/skills/agents-skills/<role>/) and global quality standards based on work order deliverables. You do NOT need to assign skills in PLAN.md unless you specifically declare an explicit override using `(Skills: <skill>)`.\n"
    "   Always append the chosen agent in parentheses to the milestone title, e.g. `- [ ] Milestone 1: Implementation of Rate Limiter (Agent: codex)`.\n"
    "6. Architecture must explicitly decide third-party dependencies and sequence an explicit scaffolding Work Order before dependent feature Work Orders.\n"
)


ARCHITECTURE_SPEC_TEMPLATE = (
    "# Architecture Specification: {{PROJECT_NAME}}\n\n"
    "## System Architecture\n"
    "Overview of system components, architectural patterns, and execution flow.\n\n"
    "## Tech Stack & Dependencies\n"
    "- Language/Runtime: {{RUNTIME}}\n"
    "- Core Frameworks: {{FRAMEWORKS}}\n"
    "- Storage/Database: {{STORAGE}}\n"
    "- Dependencies: {{DEPENDENCIES}}\n\n"
    "## Directory & Module Structure\n"
    "- Project Layout: Define clear directory structure and responsibilities.\n"
    "- Module Boundaries: Define strict boundaries between modules.\n\n"
    "## Data & Interface Contracts\n"
    "- Interfaces and Data Models: Specify contract hooks and data transfer objects.\n"
)


DESIGN_SPEC_TEMPLATE = (
    "# Design Specification: {{PROJECT_NAME}}\n\n"
    "## UI/UX Design & Theme\n"
    "- Design Aesthetics: Visual tone, color palette, typography tokens.\n"
    "- CSS Variables & Styling Tokens: Standardized design variables.\n\n"
    "## Component Hierarchy & Layout\n"
    "- Layout Grid & Containers: Page layout, responsive breakpoints.\n"
    "- DOM Structure & Hooks: Container IDs and class names for downstream code integration.\n\n"
    "## Interaction & States\n"
    "- Interaction Flows: User inputs, button activations, keyboard navigation.\n"
    "- Visual Feedback & Accessibility: Hover/focus states, ARIA attributes.\n"
)


ARCHITECTURE_RESEARCH_INSTRUCTIONS = (
    "## Architecture Research & Workflow Requirements\n\n"
    "You are Claude, the Senior Architect. Before drafting an architecture plan or authoring tasks, "
    "you MUST follow this strict multi-step sequence:\n\n"
    "### Step 1: Mandatory Codebase & Skills Research (FIRST ACTION)\n"
    "- In your FIRST action, you MUST call the `query_graph` tool (e.g. `query_graph(query='architecture')` "
    "or `query_graph(query='auth')`) to discover existing modules, patterns, and codebase conventions.\n"
    "- Do NOT call `write_file` until you have first called `query_graph` and reviewed the response.\n"
    "- Procedural Skills Discovery: Call `skill_retrieve(query='...')` and `skill_list()` to retrieve verified "
    "procedural skills and best practices relevant to the architecture and design.\n"
    "- Dynamic Tool Activation: If you need additional specialized tools to understand the codebase "
    "(such as `git_log` or `git_diff` to see how architecture evolved, `find_callers` or `impact_analysis` "
    "for dependency structure, or linters to identify existing constraints), call `request_tools(query='git')` "
    "or `request_tools(query='<tool_name>')` to dynamically activate them.\n"
    "- Web Research & Trends: You have access to `web_search(query='...')`, `image_search(query='...')`, and `web_fetch(url='...')` "
    "to look up current trends, framework documentation, library APIs, and latest technical specifications when designing the architecture stack and UI.\n\n"
    "### Step 2: Active User Alignment & Co-Design\n"
    "- Maintain an active conversation with the user to co-design and clarify requirements, tech stack, UI/UX aesthetics, and trade-offs.\n"
    "- Continue aligning and refining the specifications until receiving a green signal approval from the user (`:approve`).\n\n"
    "### Step 3: Write Playbook Artifacts in `.sync/playbook/` (AFTER RESEARCH)\n"
    "- Once research and alignment results are established, use `write_file` to author all three mandatory playbook artifacts:\n"
    "  1. `.sync/playbook/ARCHITECTURE.md`: Grounds system architecture, tech stack, directory structure, module boundaries, backend/data specifications.\n"
    "  2. `.sync/playbook/DESIGN.md`: Grounds UI/UX design, styling guidelines, color palette/theme, component hierarchy, interaction models, and accessibility.\n"
    "  3. `.sync/playbook/PLAN.md`: Grounds project description, phases, milestones, roadmap, work order specifications, and acceptance gates.\n"
    "- Agent Allocation: For each milestone in 'Milestones & Roadmap' in `PLAN.md`, decide which agent is best suited:\n"
    "  * Codex (Agent: codex) for backend implementation, business logic, and code modules.\n"
    "  * Gemini (Agent: gemini) for frontend UI, client state, and templates.\n"
    "  * Gemma (Agent: gemma) for QA verification, test execution, and test coverage.\n"
    "  * Local-LLM (Agent: local-llm) for GitOps, version tags, changelog, and release commits.\n"
    "  Append `(Agent: <agent>)` to each milestone title.\n"
    "- Dependency & Stack Decision: Explicitly specify all required third-party packages in `ARCHITECTURE.md` and `PLAN.md`. "
    "When external dependencies are needed, plan an explicit scaffolding Work Order to create or update "
    "the dependency manifest (requirements.txt or pyproject.toml) BEFORE any implementation Work Orders.\n\n"
    "### Step 4: Complete the Turn\n"
    "- After authoring the playbook files in `.sync/playbook/`, conclude the turn by emitting the final JSON decision payload "
    "declaring status 'completed' and modified_files ['.sync/playbook/ARCHITECTURE.md', '.sync/playbook/DESIGN.md', '.sync/playbook/PLAN.md'].\n"
)


WORK_ORDER_SCHEMA_TEMPLATE = (
    "### Work Order Schema Specification (.sync/work-orders/ACTIVE/WO-xxx.yaml)\n"
    "When authoring work orders for downstream worker agents, each file MUST be valid YAML "
    "conforming to schemas/work-order.schema.json.\n\n"
    "#### Dependency Scaffolding Work Order Pattern:\n"
    "When introducing third-party dependencies, author an explicit scaffolding Work Order FIRST:\n"
    "```yaml\n"
    "id: \"WO-001\"                         # Required: regex ^WO-[0-9]{3}$ matching filename stem\n"
    "milestone_id: \"Milestone 1\"           # Matching plan milestone id from PLAN.md (e.g. \"Milestone 1\")\n"
    "type: \"FEATURE\"                      # Scaffolding task type\n"
    "title: \"Configure Project Dependencies\"\n"
    "status: \"ACTIVE\"                     # Required: ACTIVE\n"
    "priority: \"P0\"                       # Scaffolding runs first\n"
    "assigned_agents:\n"
    "  - \"codex\"\n"
    "dependencies: []                     # No prior dependencies\n"
    "deliverable:\n"
    "  type: \"config\"                     # config deliverable type\n"
    "  path: \"requirements.txt\"            # or pyproject.toml\n"
    "  description: \"Project dependency manifest declaring required packages\"\n"
    "description: >\n"
    "  Create requirements.txt declaring required third-party packages.\n"
    "```\n\n"
    "#### Implementation Work Order Pattern (Dependent on Scaffolding):\n"
    "```yaml\n"
    "id: \"WO-002\"                         # Required: regex ^WO-[0-9]{3}$ matching filename stem\n"
    "milestone_id: \"Milestone 2\"           # Matching plan milestone id from PLAN.md (e.g. \"Milestone 2\")\n"
    "type: \"FEATURE\"                      # Required: PHASE, FEATURE, BUGFIX, HOTFIX, REFACTOR, RESEARCH, AUDIT, VALIDATION, FIX\n"
    "title: \"Implement Login API Endpoint\" # Required: concise task title\n"
    "status: \"ACTIVE\"                     # Required: READY, PENDING, ACTIVE, BLOCKED, COMPLETE, COMPLETED\n"
    "priority: \"P1\"                       # Required: P0, P1, P2, P3\n"
    "assigned_agents:                     # Required: list of worker agent IDs\n"
    "  - \"codex\"                          # e.g. \"codex\" for backend, \"gemini\" for frontend, \"gemma\" for QA\n"
    "dependencies: [\"WO-001\"]             # Required: depends on scaffolding WO\n"
    "deliverable:                         # Recommended deliverable specification\n"
    "  type: \"code\"                       # code, doc, config, module\n"
    "  path: \"src/api/auth.py\"\n"
    "  description: \"Login authentication endpoint handler\"\n"
    "description: >                       # Detailed implementation requirements for the worker\n"
    "  Implement the POST /login endpoint with credential validation.\n"
    "acceptance_criteria:                 # Concrete verifiable acceptance criteria (MUST specify interface contracts)\n"
    "  - \"Handler validates username and password credentials against database\"\n"
    "  - \"Returns 200 with JWT token on success and 401 on invalid credentials\"\n"
    "```\n\n"
    "#### QA & Verification Work Order Pattern (Delegation to Gemma):\n"
    "```yaml\n"
    "id: \"WO-003\"\n"
    "milestone_id: \"Milestone 2\"\n"
    "type: \"VALIDATION\"                  # Mandatory: VALIDATION (QA is an assigned agent, NEVER a work-order type)\n"
    "title: \"Verify Component Implementation\"\n"
    "status: \"ACTIVE\"\n"
    "priority: \"P1\"\n"
    "assigned_agents:\n"
    "  - \"gemma\"\n"
    "dependencies: [\"WO-002\"]\n"
    "deliverable:\n"
    "  type: \"code\"                       # Mandatory: 'code' for test suites under tests/; 'doc' for QA reports\n"
    "  path: \"tests/test_calculator.py\"\n"
    "  description: \"Automated verification test suite and quality assertions\"\n"
    "description: >\n"
    "  Independently test and verify the component implementation.\n"
    "acceptance_criteria:\n"
    "  - \"All unit and edge-case tests pass\"\n"
    "  - \"Verdict recorded in .sync/reviews/ or .sync/qa/\"\n"
    "```\n\n"
    "#### Cross-Component Integration Guidance:\n"
    "When decomposing a multi-file feature (e.g. HTML, CSS, JS), the parent Work Order (e.g. index.html) MUST define "
    "explicit `acceptance_criteria` specifying the container markup, classes, and element IDs (e.g. #animated-name) "
    "that downstream scripts and styles hook into. Downstream Work Orders must reference those exact IDs. "
    "Never leave parent deliverables as empty placeholder scaffolding.\n"
)


CONTRACT_SCHEMA_TEMPLATE = (
    "### Contract Schema Specification (.sync/contracts/WO-xxx.yaml)\n"
    "Every work order MUST have a corresponding governing contract conforming to schemas/contract.schema.json.\n\n"
    "#### Scaffolding Contract (Authorizes Dependency Manifest Authoring):\n"
    "```yaml\n"
    "schema_version: 1                    # Schema version integer\n"
    "agent_id: \"codex\"                    # Required: worker agent ID\n"
    "work_order: \"WO-001\"                 # Matching scaffolding work order ID\n"
    "identity:\n"
    "  role: \"backend\"\n"
    "  reports_to: \"claude\"\n"
    "scope:\n"
    "  allow:                             # Explicitly authorizes manifest paths\n"
    "    - module: \"requirements.txt\"\n"
    "  deny:\n"
    "    - module: \".git/**\"\n"
    "  write: \"read-write\"\n"
    "budget:\n"
    "  max_files_touched: 5\n"
    "  max_tokens: 30000\n"
    "```\n\n"
    "#### Implementation Contract (Confined Scope - Manifest Denied/Excluded):\n"
    "```yaml\n"
    "schema_version: 1                    # Schema version integer\n"
    "agent_id: \"codex\"                    # Required: worker agent ID (e.g. codex, gemini)\n"
    "work_order: \"WO-002\"                 # Required: matching work order ID (regex ^WO-[0-9]{3}$)\n"
    "identity:\n"
    "  role: \"backend\"                    # Worker role\n"
    "  reports_to: \"claude\"\n"
    "scope:\n"
    "  allow:                             # Confined strictly to application deliverables\n"
    "    - module: \"src/**\"\n"
    "  deny:                              # Manifests excluded from implementation worker scope\n"
    "    - module: \".git/**\"\n"
    "  write: \"read-write\"                # Required: read-write or read-only\n"
    "budget:\n"
    "  max_files_touched: 10\n"
    "  max_tokens: 30000\n"
    "```\n"
)


@dataclass
class TechStack:
    backend_language: str | None = None   # "javascript", "typescript", "python", "go", "rust"
    backend_framework: str | None = None  # "express", "flask", "fastapi", "django", "nest"
    frontend_framework: str | None = None # "react", "vue", "angular", "svelte", "html"
    database: str | None = None           # "postgresql", "mysql", "sqlite", "mongodb"
    dependency_manifest: str | None = None # "package.json", "requirements.txt", "pyproject.toml", "Cargo.toml", "go.mod"
    is_ambiguous: bool = False
    ambiguity_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend_language": self.backend_language,
            "backend_framework": self.backend_framework,
            "frontend_framework": self.frontend_framework,
            "database": self.database,
            "dependency_manifest": self.dependency_manifest,
            "is_ambiguous": self.is_ambiguous,
            "ambiguity_reason": self.ambiguity_reason,
        }


@dataclass
class PlanMilestone:
    id: str
    title: str
    status: str  # "COMPLETED" or "PENDING"
    tasks: list[str] = field(default_factory=list)
    agent: str | None = None  # semantic agent metadata parsed from "(Agent: <id>)"
    skills: list[str] = field(default_factory=list)  # semantic skills chosen by architect "(Skills: <id>)"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "tasks": list(self.tasks),
            "agent": self.agent,
            "skills": list(self.skills),
        }


@dataclass
class PlanStructure:
    project_name: str
    title: str
    architecture_overview: str
    milestones: list[PlanMilestone] = field(default_factory=list)
    raw_content: str = ""
    tech_stack: TechStack | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {
            "project_name": self.project_name,
            "title": self.title,
            "architecture_overview": self.architecture_overview,
            "milestones": [m.to_dict() for m in self.milestones],
        }
        if self.tech_stack:
            data["tech_stack"] = self.tech_stack.to_dict()
        return data

    @property
    def milestone_ids(self) -> list[str]:
        return [m.id for m in self.milestones]

    def get_milestone(self, milestone_id: str) -> PlanMilestone | None:
        for m in self.milestones:
            if m.id.lower() == milestone_id.lower() or m.title.lower() == milestone_id.lower():
                return m
        return None


def validate_plan_structure(content: str) -> tuple[bool, list[str]]:
    """Validate that PLAN.md conforms to required architectural and milestone sections.

    Returns:
        tuple of (is_valid, list of error messages)
    """
    errors: list[str] = []
    if not content or not content.strip():
        return False, ["PLAN.md content is empty"]

    # 1. Heading 1 (Title)
    title_match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    if not title_match:
        errors.append("PLAN.md is missing a top-level '# ' heading (e.g. '# Project Plan: <name>')")
    else:
        title_text = title_match.group(1).lower()
        if "plan" not in title_text:
            errors.append("Top-level heading must reference 'Plan' (e.g. '# Project Plan: <name>')")

    # 2. Architecture Section
    arch_match = re.search(
        r"^##\s+.*(?:Architecture|Technical Design|Core Technologies|Tech Stack|Technology Stack|System Design|Stack).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not arch_match:
        errors.append("PLAN.md is missing a '## Current Architecture' (or '## Architecture') section")

    # 3. Milestones & Roadmap Section
    milestones_match = re.search(
        r"^##\s+.*(?:Milestones|Roadmap|Tasks|Work Packages|Implementation).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not milestones_match:
        errors.append("PLAN.md is missing a '## Milestones & Roadmap' (or '## Roadmap') section")

    # 4. Actionable Tasks / Milestones Checklists
    checklist_match = re.search(r"^\s*-\s*\[([ xX])\]\s+(.+)$", content, re.MULTILINE)
    if not checklist_match:
        errors.append("PLAN.md must contain at least one checklist item (e.g. '- [ ] Milestone 1: ...')")

    return len(errors) == 0, errors


def repair_plan_structure(content: str, default_name: str = "Project") -> str:
    """Auto-repair common structural and formatting deviations in PLAN.md content."""
    if not content or not content.strip():
        return (
            f"# Project Plan: {default_name}\n\n"
            f"## Current Architecture\n- Initial stack design and architecture.\n\n"
            f"## Milestones & Roadmap\n- [ ] Milestone 1: Initial Setup\n- [ ] Milestone 2: Core Development\n"
        )

    text = content.strip()
    chat_greeting_phrases = (
        "hey!", "hey there", "hello!", "good to meet you",
        "what's on your mind", "what would you like to build",
        "i'd love to hear", "before we dive into anything",
    )
    content_lower = text.lower()
    has_chat_greetings = any(g in content_lower for g in chat_greeting_phrases)
    has_milestone_checklist = bool(re.search(r"-\s*\[[ xX]\]\s+milestone", text, re.IGNORECASE))
    has_plan_title = bool(re.search(r"^#\s+.*plan", text, re.IGNORECASE | re.MULTILINE))
    if has_chat_greetings and not has_milestone_checklist and not has_plan_title:
        return content

    title_match = re.search(r"^#\s+(.+)$", text, re.MULTILINE)
    if not title_match:
        text = f"# Project Plan: {default_name}\n\n{text}"
    else:
        title_line = title_match.group(0)
        title_text = title_match.group(1).strip()
        if "plan" not in title_text.lower():
            text = text.replace(title_line, f"# Project Plan: {title_text}", 1)

    arch_match = re.search(
        r"^##\s+.*(?:Architecture|Technical Design|Core Technologies|Tech Stack|Technology Stack|System Design|Stack).*$",
        text,
        re.MULTILINE | re.IGNORECASE,
    )
    if not arch_match:
        sub_arch = re.search(r"^###\s+.*(?:Architecture|Technical Design|Stack).*$", text, re.MULTILINE | re.IGNORECASE)
        if sub_arch:
            text = text.replace(sub_arch.group(0), "## Current Architecture", 1)
        else:
            title_end = text.find("\n")
            if title_end != -1:
                text = (
                    text[:title_end]
                    + "\n\n## Current Architecture\n- Core system architecture and technical design."
                    + text[title_end:]
                )
            else:
                text += "\n\n## Current Architecture\n- Core system architecture and technical design."

    milestones_match = re.search(
        r"^##\s+.*(?:Milestones|Roadmap|Tasks|Work Packages|Implementation).*$",
        text,
        re.MULTILINE | re.IGNORECASE,
    )
    if not milestones_match:
        sub_m = re.search(r"^###\s+.*(?:Milestones|Roadmap|Tasks).*$", text, re.MULTILINE | re.IGNORECASE)
        if sub_m:
            text = text.replace(sub_m.group(0), "## Milestones & Roadmap", 1)
        else:
            is_ui = bool(re.search(r"\b(?:ui|frontend|web|html|css|react|vue|svelte|landing|login page|website|portfolio|animated)\b", text, re.IGNORECASE))
            default_agent = "(Agent: gemini)" if is_ui else "(Agent: codex)"
            default_title = "Frontend Interface & User Experience" if is_ui else "Core Implementation"
            text += f"\n\n## Milestones & Roadmap\n- [ ] Milestone 1: {default_title} {default_agent}"

    checklist_match = re.search(r"^\s*-\s*\[([ xX])\]\s+(.+)$", text, re.MULTILINE)
    if not checklist_match:
        def _replace_num_or_bullet(match: re.Match) -> str:
            val = match.group(1).strip()
            if not val.lower().startswith("milestone"):
                val = f"Milestone: {val}"
            return f"- [ ] {val}"

        new_text = re.sub(r"^\s*(?:\d+[\.\)]|[*•])\s+(.+)$", _replace_num_or_bullet, text, flags=re.MULTILINE)
        if re.search(r"^\s*-\s*\[([ xX])\]\s+(.+)$", new_text, re.MULTILINE):
            text = new_text
        else:
            is_ui = bool(re.search(r"\b(?:ui|frontend|web|html|css|react|vue|svelte|landing|login page|website|portfolio|animated)\b", text, re.IGNORECASE))
            default_agent = "(Agent: gemini)" if is_ui else "(Agent: codex)"
            default_title = "Frontend Implementation Tasks" if is_ui else "Implementation Tasks"
            text += f"\n- [ ] Milestone 1: {default_title} {default_agent}"

    return text


def parse_tech_stack(content: str, project_path: Path | str | None = None) -> TechStack:
    """Parse technology stack, frameworks, and manifests from PLAN.md and existing project config."""
    # 1. Search for architecture/tech stack sections
    arch_match = re.search(
        r"^##\s+.*(?:Architecture|Technical Design|Core Technologies|Stack)[^\n]*\n(.*?)(?=^##|\Z)",
        content,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    arch_text = arch_match.group(1).strip() if arch_match else ""
    full_text = f"{arch_text}\n{content}"

    # Extract explicit key-value fields if present
    backend_val = ""
    frontend_val = ""
    db_val = ""

    b_match = re.search(r"(?:^|\n)\s*[-*]?\s*\**backend(?:\s+stack)?\**\s*:\s*([^\n]+)", full_text, re.IGNORECASE)
    if b_match:
        backend_val = b_match.group(1).strip()

    f_match = re.search(r"(?:^|\n)\s*[-*]?\s*\**frontend(?:\s+stack)?\**\s*:\s*([^\n]+)", full_text, re.IGNORECASE)
    if f_match:
        frontend_val = f_match.group(1).strip()

    d_match = re.search(r"(?:^|\n)\s*[-*]?\s*\**database\**\s*:\s*([^\n]+)", full_text, re.IGNORECASE)
    if d_match:
        db_val = d_match.group(1).strip()

    search_scope = arch_text or content

    # Check for explicit ambiguity/conflict in backend_val
    if backend_val:
        b_lower = backend_val.lower()
        b_node = bool(re.search(r"\b(node(?:\.js)?|express(?:\.js)?|javascript)\b", b_lower))
        b_py = bool(re.search(r"\b(python(?:3)?|flask|fastapi|django)\b", b_lower))
        b_go = bool(re.search(r"\b(go|golang)\b", b_lower))
        b_rust = bool(re.search(r"\b(rust)\b", b_lower))

        competing = [k for k, v in [("node", b_node), ("python", b_py), ("go", b_go), ("rust", b_rust)] if v]
        if len(competing) > 1:
            # Check for alternative/choice phrasing
            is_alternative = bool(re.search(
                r"(?:choose\s+one|pick\s+one|select\s+one|either\s+|\bor\b|tbd|tba|decide|preference|preferred)",
                b_lower,
            ))
            if not is_alternative:
                # Also detect "X/Y" where slash directly separates competing technologies
                slash_parts = [p.strip() for p in b_lower.split("/")]
                tech_in_slash = sum(1 for p in slash_parts if re.search(
                    r"\b(node(?:\.js)?|python(?:3)?|go(?:lang)?|rust)\b", p
                ))
                if tech_in_slash >= 2:
                    is_alternative = True
            if not is_alternative:
                return TechStack(
                    is_ambiguous=True,
                    ambiguity_reason=f"Conflicting backend technologies explicitly declared: {', '.join(competing)}",
                )

    backend_lang = None
    backend_fw = None
    manifest = None

    if backend_val:
        b_lower = backend_val.lower()
        b_node = bool(re.search(r"\b(node(?:\.js)?|express(?:\.js)?|javascript)\b", b_lower))
        b_py = bool(re.search(r"\b(python(?:3)?|flask|fastapi|django)\b", b_lower))
        b_go = bool(re.search(r"\b(go|golang)\b", b_lower))
        b_rust = bool(re.search(r"\b(rust)\b", b_lower))
        competing = [k for k, v in [("node", b_node), ("python", b_py), ("go", b_go), ("rust", b_rust)] if v]

        chosen_candidate = None
        if len(competing) > 1 and project_path:
            pp = Path(project_path).resolve()
            if (pp / "package.json").is_file() and "node" in competing:
                chosen_candidate = "node"
            elif ((pp / "requirements.txt").is_file() or (pp / "pyproject.toml").is_file()) and "python" in competing:
                chosen_candidate = "python"
            elif (pp / "go.mod").is_file() and "go" in competing:
                chosen_candidate = "go"
            elif (pp / "Cargo.toml").is_file() and "rust" in competing:
                chosen_candidate = "rust"

        if not chosen_candidate and len(competing) > 1:
            cand_positions = []
            for cand, pattern in [
                ("node", r"\b(node(?:\.js)?|express(?:\.js)?|javascript)\b"),
                ("python", r"\b(python(?:3)?|flask|fastapi|django)\b"),
                ("go", r"\b(go|golang)\b"),
                ("rust", r"\b(rust)\b"),
            ]:
                if cand in competing:
                    m = re.search(pattern, b_lower)
                    if m:
                        cand_positions.append((m.start(), cand))
            if cand_positions:
                cand_positions.sort()
                chosen_candidate = cand_positions[0][1]

        if (chosen_candidate == "node") or (not chosen_candidate and re.search(r"\b(node(?:\.js)?|express(?:\.js)?|javascript)\b", b_lower)):
            backend_lang = "typescript" if re.search(r"\btypescript\b", b_lower) else "javascript"
            if re.search(r"\bexpress(?:\.js)?\b", b_lower):
                backend_fw = "express"
            elif re.search(r"\bnest(?:\.js)?\b", b_lower):
                backend_fw = "nest"
            manifest = "package.json"
        elif (chosen_candidate == "python") or (not chosen_candidate and re.search(r"\b(python(?:3)?|flask|fastapi|django)\b", b_lower)):
            backend_lang = "python"
            if re.search(r"\bflask\b", b_lower):
                backend_fw = "flask"
            elif re.search(r"\bfastapi\b", b_lower):
                backend_fw = "fastapi"
            elif re.search(r"\bdjango\b", b_lower):
                backend_fw = "django"
            manifest = "requirements.txt"
        elif (chosen_candidate == "go") or (not chosen_candidate and re.search(r"\b(go|golang)\b", b_lower)):
            backend_lang = "go"
            manifest = "go.mod"
        elif (chosen_candidate == "rust") or (not chosen_candidate and re.search(r"\b(rust)\b", b_lower)):
            backend_lang = "rust"
            manifest = "Cargo.toml"

    # If backend not determined from explicit line, check project on disk
    if not backend_lang and project_path:
        pp = Path(project_path).resolve()
        if (pp / "package.json").is_file():
            backend_lang = "javascript"
            manifest = "package.json"
        elif (pp / "requirements.txt").is_file() or (pp / "pyproject.toml").is_file():
            backend_lang = "python"
            manifest = "requirements.txt" if (pp / "requirements.txt").is_file() else "pyproject.toml"
        elif (pp / "Cargo.toml").is_file():
            backend_lang = "rust"
            manifest = "Cargo.toml"
        elif (pp / "go.mod").is_file():
            backend_lang = "go"
            manifest = "go.mod"

    # If still not determined, check architecture overview
    if not backend_lang:
        scope_lower = search_scope.lower()
        has_node = bool(re.search(r"\b(node(?:\.js)?|express(?:\.js)?)\b", scope_lower))
        has_python = bool(re.search(r"\b(python(?:3)?|flask|fastapi|django)\b", scope_lower))
        has_go = bool(re.search(r"\b(golang|go\.mod)\b", scope_lower))
        has_rust = bool(re.search(r"\b(rust|cargo\.toml)\b", scope_lower))

        active = [k for k, v in [("node", has_node), ("python", has_python), ("go", has_go), ("rust", has_rust)] if v]
        if len(active) == 1:
            cand = active[0]
            if cand == "node":
                backend_lang = "typescript" if re.search(r"\btypescript\b", scope_lower) else "javascript"
                if re.search(r"\bexpress(?:\.js)?\b", scope_lower):
                    backend_fw = "express"
                manifest = "package.json"
            elif cand == "python":
                backend_lang = "python"
                if re.search(r"\bflask\b", scope_lower):
                    backend_fw = "flask"
                elif re.search(r"\bfastapi\b", scope_lower):
                    backend_fw = "fastapi"
                elif re.search(r"\bdjango\b", scope_lower):
                    backend_fw = "django"
                manifest = "requirements.txt"
            elif cand == "go":
                backend_lang = "go"
                manifest = "go.mod"
            elif cand == "rust":
                backend_lang = "rust"
                manifest = "Cargo.toml"
        elif len(active) > 1:
            arch_b_node = bool(re.search(r"\b(node(?:\.js)?|express(?:\.js)?)\b", arch_text.lower()))
            arch_b_py = bool(re.search(r"\b(python(?:3)?|flask|fastapi|django)\b", arch_text.lower()))
            if arch_b_node and arch_b_py:
                return TechStack(
                    is_ambiguous=True,
                    ambiguity_reason="Contradictory backend stack specified: both Node.js and Python referenced in architecture section",
                )

    # Detect frontend framework
    target_frontend_text = f"{frontend_val} {search_scope}".lower()
    frontend_fw = None
    if re.search(r"\breact(?:\.js)?\b", target_frontend_text):
        frontend_fw = "react"
    elif re.search(r"\bvue(?:\.js)?\b", target_frontend_text):
        frontend_fw = "vue"
    elif re.search(r"\bsvelte\b", target_frontend_text):
        frontend_fw = "svelte"
    elif re.search(r"\bhtml\b", target_frontend_text):
        frontend_fw = "html"

    # Database
    database = None
    target_db_text = f"{db_val} {search_scope}".lower()
    if re.search(r"\bpostgres(?:ql)?\b", target_db_text):
        database = "postgresql"
    elif re.search(r"\bsqlite\b", target_db_text):
        database = "sqlite"
    elif re.search(r"\bmongo(?:db)?\b", target_db_text):
        database = "mongodb"
    elif re.search(r"\bmysql\b", target_db_text):
        database = "mysql"

    return TechStack(
        backend_language=backend_lang,
        backend_framework=backend_fw,
        frontend_framework=frontend_fw,
        database=database,
        dependency_manifest=manifest,
        is_ambiguous=False,
    )


def parse_plan(content: str, project_path: Path | str | None = None) -> PlanStructure:
    """Parse PLAN.md into structured data usable downstream by Architect and TUI."""
    content = content.replace("\r\n", "\n")
    is_valid, errors = validate_plan_structure(content)
    if not is_valid:
        raise PlanValidationError(f"Invalid PLAN.md structure: {'; '.join(errors)}")

    # Extract title and project name
    title_match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    title = title_match.group(1).strip() if title_match else "Project Plan"
    project_name = ""
    if ":" in title:
        project_name = title.split(":", 1)[1].strip()
    else:
        project_name = title

    # Extract Architecture overview
    arch_match = re.search(
        r"^##\s+[^\n]*(?:Architecture|Technical Design|Core Technologies)[^\n]*\n(.*?)(?=^##\s+|\Z)",
        content,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    architecture_overview = arch_match.group(1).strip() if arch_match else ""

    # Extract Milestones
    milestones: list[PlanMilestone] = []
    milestone_section_match = re.search(
        r"^##\s+[^\n]*(?:Milestones|Roadmap)[^\n]*\n(.*?)(?=^##\s+|\Z)",
        content,
        re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    if milestone_section_match:
        section_text = milestone_section_match.group(1)
        current_milestone: PlanMilestone | None = None
        current_milestone_is_heading = False
        for line in section_text.splitlines():
            line_str = line.rstrip()
            if not line_str.strip():
                continue

            heading_match = re.match(r"^#{3,4}\s+(?:\[([ xX])\]\s+)?(.*)$", line_str)
            cb_match = re.match(r"^-\s*(?:\*\*)?\[([ xX])\](?:\*\*)?\s*(.*)$", line_str) if not heading_match else None

            # Subtask under heading milestone (can be column 0 or indented)
            if current_milestone and current_milestone_is_heading and not heading_match:
                task_m = re.match(r"^\s*-\s+(?:\[[ xX]\]\s+)?(.*)$", line_str)
                if task_m:
                    current_milestone.tasks.append(task_m.group(1).strip())
                    continue

            # Subtask under bullet milestone (must be indented)
            if current_milestone and not current_milestone_is_heading and re.match(r"^\s{2,}-\s+(?:\[[ xX]\]\s+)?(.*)$", line_str):
                task_text = re.match(r"^\s{2,}-\s+(?:\[[ xX]\]\s+)?(.*)$", line_str).group(1).strip()
                current_milestone.tasks.append(task_text)
                continue

            is_match = heading_match or cb_match
            if is_match:
                checked = False
                if heading_match:
                    checked = (heading_match.group(1) or "").lower() == "x"
                    raw_content = heading_match.group(2).strip()
                    current_milestone_is_heading = True
                else:
                    checked = cb_match.group(1).lower() == "x"
                    raw_content = cb_match.group(2).strip()
                    current_milestone_is_heading = False

                # Clean leading/trailing markdown asterisks from raw content
                raw_content = re.sub(r"^\*\*", "", raw_content)
                raw_content = re.sub(r"\*\*\s*$", "", raw_content).strip()

                # 1. Extract Agent annotation: (Agent: <name>) or ; Agent: <name> or (agent: <name>)
                m_agent: str | None = None
                agent_match = re.search(r"[\(;]?\s*(?:Agent|agent)\s*:\s*([a-zA-Z0-9_\-/ ]+)\s*[\)]?", raw_content)
                if agent_match:
                    m_agent = agent_match.group(1).strip().lower()
                    raw_content = (raw_content[: agent_match.start()] + raw_content[agent_match.end() :]).strip()

                # 2. Extract Skills annotation: (Skills: ...) or ; Skills: ...
                m_skills: list[str] = []
                skills_match = re.search(r"[\(;]?\s*(?:Skills|skills)\s*:\s*([^);]+)\s*[\)]?", raw_content)
                if skills_match:
                    raw_skills = skills_match.group(1).split(",")
                    m_skills = [s.strip().lower() for s in raw_skills if s.strip()]
                    raw_content = (raw_content[: skills_match.start()] + raw_content[skills_match.end() :]).strip()

                # 3. Clean leftover empty brackets or parentheses: e.g. '()', '(; )', '( )'
                raw_content = re.sub(r"\(\s*[;,]?\s*\)", "", raw_content).strip()

                # 4. Extract Milestone ID and semantic title
                # Check if wrapped in bold markdown: **Milestone 1 — Title** (details)
                bold_match = re.match(r"^\*\*([^*]+)\*\*(.*)$", raw_content)
                if bold_match:
                    head = bold_match.group(1).strip()
                    tail = bold_match.group(2).strip()
                    sub = re.match(r"^((?:Milestone|Phase|Step|M|Task)\s*[0-9A-Za-z]+)\s*[:—–-]\s*(.*)$", head, re.I)
                    if sub:
                        m_id = sub.group(1).strip()
                        m_title = sub.group(2).strip()
                    else:
                        colon = re.match(r"^([^:—–]+)[:—–]\s*(.*)$", head)
                        if colon:
                            m_id = colon.group(1).strip()
                            m_title = colon.group(2).strip()
                        else:
                            m_id = f"M{len(milestones) + 1}"
                            m_title = head
                    if tail:
                        tail_clean = tail.strip().lstrip("—–-:,;").strip()
                        if tail_clean:
                            m_title = f"{m_title} {tail_clean}" if tail_clean.startswith("(") else f"{m_title} ({tail_clean})"
                else:
                    clean = re.sub(r"\*\*", "", raw_content).strip()
                    sub = re.match(r"^((?:Milestone|Phase|Step|M|Task)\s*[0-9A-Za-z]+)\s*[:—–-]\s*(.*)$", clean, re.I)
                    if sub:
                        m_id = sub.group(1).strip()
                        m_title = sub.group(2).strip()
                    else:
                        colon = re.match(r"^([^:—–]+)[:—–]\s*(.*)$", clean)
                        if colon and len(colon.group(1).split()) <= 4:
                            m_id = colon.group(1).strip()
                            m_title = colon.group(2).strip()
                        else:
                            m_id = f"M{len(milestones) + 1}"
                            m_title = clean

                # Final cleanup of m_title
                m_title = m_title.strip().rstrip("—–-:,;").strip()
                # Zero-entropy guard: If title resolved degenerate or just an agent name, restore from raw
                if re.match(r"^(gemini|codex|gemma|claude|local-llm)\)?$", m_title, re.I):
                    m_title = raw_content.strip()

                current_milestone = PlanMilestone(
                    id=m_id,
                    title=m_title,
                    status="COMPLETED" if checked else "PENDING",
                    tasks=[],
                    agent=m_agent,
                    skills=m_skills,
                )
                milestones.append(current_milestone)

    tech_stack = parse_tech_stack(content, project_path=project_path)

    return PlanStructure(
        project_name=project_name,
        title=title,
        architecture_overview=architecture_overview,
        milestones=milestones,
        raw_content=content,
        tech_stack=tech_stack,
    )


def validate_plan_file(path: Path) -> tuple[bool, list[str]]:
    """Validate a PLAN.md file on disk."""
    if not path.exists():
        return False, [f"File not found: {path}"]
    try:
        content = path.read_text(encoding="utf-8")
        return validate_plan_structure(content)
    except Exception as exc:
        return False, [f"Failed to read {path}: {exc}"]


def extract_plan_from_text(raw_text: str, default_title: str = "System Architecture") -> str | None:
    """Extract or normalize a valid PLAN.md markdown string from raw model text.

    Supports:
    - Fenced markdown blocks (```markdown ... ``` or ```plan ... ```)
    - Raw markdown starting with '# Project Plan' (or '# ... Plan')
    - Body text that has '## Architecture' and '## Milestones' sections with tasks,
      automatically prepending '# Project Plan: <default_title>'.
    """
    if not raw_text or not raw_text.strip():
        return None

    text = raw_text.strip()

    # 1. Check for fenced markdown block containing a plan
    fenced_blocks = re.findall(r"```(?:markdown|md|plan)?\s*(\n#[^`]+)```", text, re.DOTALL | re.IGNORECASE)
    for block in fenced_blocks:
        b = block.strip()
        is_val, _ = validate_plan_structure(b)
        if is_val:
            return b

    # 2. Check if text contains a top-level heading '# ... Plan'
    plan_heading_match = re.search(r"(^#\s+.*Plan.*$)", text, re.MULTILINE | re.IGNORECASE)
    if plan_heading_match:
        start_idx = plan_heading_match.start()
        candidate = text[start_idx:].strip()
        # strip trailing json code block if present
        candidate = re.sub(r"```(?:json)?\s*\{.*?\}\s*```\s*$", "", candidate, flags=re.DOTALL).strip()
        is_val, _ = validate_plan_structure(candidate)
        if is_val:
            return candidate

    # 3. If text contains '## Architecture' and '## Milestones' but lacks a top-level '# Project Plan:'
    has_arch = bool(re.search(r"^##\s+.*(?:Architecture|Technical Design|Core Technologies).*$", text, re.MULTILINE | re.IGNORECASE))
    has_milestones = bool(re.search(r"^##\s+.*(?:Milestones|Roadmap).*$", text, re.MULTILINE | re.IGNORECASE))
    has_checklist = bool(re.search(r"^\s*-\s*\[([ xX])\]\s+(.+)$", text, re.MULTILINE))

    if has_arch and has_milestones and has_checklist:
        first_section = re.search(r"^##\s+", text, re.MULTILINE)
        if first_section:
            body = text[first_section.start():].strip()
            body = re.sub(r"```(?:json)?\s*\{.*?\}\s*```\s*$", "", body, flags=re.DOTALL).strip()
            candidate = f"# Project Plan: {default_title}\n\n{body}"
            is_val, _ = validate_plan_structure(candidate)
            if is_val:
                return candidate

    return None


def resolve_playbook_file(workspace: Path | str, filename: str) -> Path:
    """Resolve a playbook artifact file with canonical precedence:
    0. Authoritative ControlStore playbook/<filename> (when Control Store v2 is active and populated)
    1. <workspace>/.sync/playbook/<filename>
    2. <workspace>/<filename>
    3. <workspace>/.sync/<filename>
    Returns the first path that exists, or defaults to <workspace>/.sync/playbook/<filename>.
    """
    ws = Path(workspace).resolve()
    clean_name = Path(filename).name
    try:
        from validators.kernel.control_store import ControlStore, is_control_store_v2_enabled

        if is_control_store_v2_enabled():
            ctrl_p = ControlStore.for_project(ws).resolve_path(f"playbook/{clean_name}")
            if ctrl_p.is_file() and not ctrl_p.is_symlink():
                return ctrl_p
    except Exception:
        pass
    primary = ws / ".sync" / "playbook" / clean_name
    if primary.is_file():
        return primary
    root_fallback = ws / clean_name
    if root_fallback.is_file():
        return root_fallback
    sync_fallback = ws / ".sync" / clean_name
    if sync_fallback.is_file():
        return sync_fallback
    return primary


def validate_architecture_structure(content: str) -> tuple[bool, list[str]]:
    """Validate that ARCHITECTURE.md conforms to required architecture, stack, and module sections.

    Returns:
        tuple of (is_valid, list of error messages)
    """
    errors: list[str] = []
    if not content or not content.strip():
        return False, ["ARCHITECTURE.md content is empty"]

    # 1. Heading 1 (Title)
    title_match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    if not title_match:
        errors.append("ARCHITECTURE.md is missing a top-level '# ' heading (e.g. '# Architecture: <name>')")
    else:
        title_text = title_match.group(1).lower()
        if "architecture" not in title_text and "system" not in title_text:
            errors.append("Top-level heading must reference 'Architecture' (e.g. '# Architecture: <name>')")

    # 2. System Architecture / Overview
    arch_match = re.search(
        r"^##\s+.*(?:Architecture|System Architecture|Overview|System Design|Components).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not arch_match:
        errors.append("ARCHITECTURE.md is missing a '## System Architecture' (or '## Architecture Overview') section")

    # 3. Tech Stack & Dependencies
    stack_match = re.search(
        r"^##\s+.*(?:Stack|Dependencies|Technologies|Tech Stack|Core Technologies).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not stack_match:
        errors.append("ARCHITECTURE.md is missing a '## Tech Stack & Dependencies' section")

    # 4. Directory & Module Boundaries / Structure
    module_match = re.search(
        r"^##\s+.*(?:Structure|Module|Boundaries|Directory|Project Structure|Layout).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not module_match:
        errors.append("ARCHITECTURE.md is missing a '## Directory & Module Structure' section")

    return len(errors) == 0, errors


def validate_design_structure(content: str) -> tuple[bool, list[str]]:
    """Validate that DESIGN.md conforms to UI/UX design, styling, and layout sections.

    Returns:
        tuple of (is_valid, list of error messages)
    """
    errors: list[str] = []
    if not content or not content.strip():
        return False, ["DESIGN.md content is empty"]

    # 1. Heading 1 (Title)
    title_match = re.search(r"^#\s+(.+)$", content, re.MULTILINE)
    if not title_match:
        errors.append("DESIGN.md is missing a top-level '# ' heading (e.g. '# Design: <name>')")
    else:
        title_text = title_match.group(1).lower()
        if "design" not in title_text and "ui" not in title_text and "ux" not in title_text:
            errors.append("Top-level heading must reference 'Design' (e.g. '# Design: <name>')")

    # 2. UI/UX Design System / Theme
    theme_match = re.search(
        r"^##\s+.*(?:Design|Theme|Visual|Color|Styling|Brand|UI/UX).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not theme_match:
        errors.append("DESIGN.md is missing a '## UI/UX Design & Theme' (or '## Visual Design') section")

    # 3. Component Hierarchy & Layout
    comp_match = re.search(
        r"^##\s+.*(?:Component|Hierarchy|Layout|Wireframe|View|Page).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not comp_match:
        errors.append("DESIGN.md is missing a '## Component Hierarchy & Layout' section")

    # 4. Interaction & States
    inter_match = re.search(
        r"^##\s+.*(?:Interaction|State|Flow|Behavior|Accessibility|Feedback).*$",
        content,
        re.MULTILINE | re.IGNORECASE,
    )
    if not inter_match:
        errors.append("DESIGN.md is missing a '## Interaction & States' section")

    return len(errors) == 0, errors


def validate_playbook_artifacts(workspace: Path | str) -> dict[str, tuple[bool, list[str]]]:
    """Validate all three mandatory playbook artifacts in .sync/playbook/ (or fallback locations)."""
    ws = Path(workspace).resolve()
    results: dict[str, tuple[bool, list[str]]] = {}

    arch_file = resolve_playbook_file(ws, "ARCHITECTURE.md")
    if arch_file.is_file():
        results["ARCHITECTURE.md"] = validate_architecture_structure(arch_file.read_text(encoding="utf-8"))
    else:
        results["ARCHITECTURE.md"] = (False, ["ARCHITECTURE.md is missing from .sync/playbook/"])

    design_file = resolve_playbook_file(ws, "DESIGN.md")
    if design_file.is_file():
        results["DESIGN.md"] = validate_design_structure(design_file.read_text(encoding="utf-8"))
    else:
        results["DESIGN.md"] = (False, ["DESIGN.md is missing from .sync/playbook/"])

    plan_file = resolve_playbook_file(ws, "PLAN.md")
    if plan_file.is_file():
        results["PLAN.md"] = validate_plan_structure(plan_file.read_text(encoding="utf-8"))
    else:
        results["PLAN.md"] = (False, ["PLAN.md is missing from .sync/playbook/"])

    return results


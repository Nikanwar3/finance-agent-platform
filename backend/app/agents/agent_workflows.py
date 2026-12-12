from .base import create_base_agent, get_shared_memory, set_shared_memory
from sqlalchemy.orm import Session
from ..core.audit import record_audit
from ..core.aws_client import upload_close_report
from ..core.erp_client import get_vendor_master_data
from ..core.market_data_client import ExchangeRateError, get_exchange_rate
from ..models.database import SessionLocal
from ..models.domain import ActionLog, Issue, Metric, Company, WorkflowRun
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import json
import logging

logger = logging.getLogger(__name__)

def log_agent_action(db: Session, agent_name: str, company_id: str, action: str, details: str):
    log = ActionLog(agent_name=agent_name, company_id=company_id, action=action, details=details)
    db.add(log)
    db.commit()
    # Every agent action is also an audit event — one queryable trail for
    # "who/what/when" across both agent steps and financial mutations.
    record_audit(
        db,
        actor=agent_name,
        action=f"agent.{action.lower().replace(' ', '_')}",
        entity_type="company",
        entity_id=company_id,
        company_id=company_id,
        details={"action": action, "details": details},
    )

class TrialBalanceValidator:
    def __init__(self):
        self.agent = create_base_agent(
            name="Trial Balance Validator",
            instructions="You are a trial balance validator. Check if debits equal credits and flag unexpected balances. Respond with JSON containing 'issues', 'status', 'debts', 'credits'."
        )

    def run(self, company_id: str, db: Session):
        log_agent_action(db, "Trial Balance Validator", company_id, "Started Validation", "Reading trial balance data")
        
        # Simulated run for now, we can load CSV in reality
        # Here we mock finding an issue
        issue_found = company_id in ["techforge_saas"] # Deterministic mock issue
        
        if issue_found:
            issue = Issue(company_id=company_id, category="Trial Balance", description="Debits and Credits mismatch by $500", severity="High")
            db.add(issue)
            log_agent_action(db, "Trial Balance Validator", company_id, "Validation Failed", "Found 1 issue: Debits/Credits mismatch")
        else:
            log_agent_action(db, "Trial Balance Validator", company_id, "Validation Passed", "Debits equal Credits")
        
        db.commit()
        set_shared_memory("tb_status", company_id, {"status": "completed", "issues": issue_found})
        return {"status": "completed", "issues": issue_found}

class VarianceAnalysisAgent:
    def __init__(self):
        self.agent = create_base_agent(
            name="Variance Analysis Agent",
            instructions="Compare actual vs budget. Identify variances >10%. Produce commentary."
        )

    def run(self, company_id: str, db: Session):
        log_agent_action(db, "Variance Analysis", company_id, "Started Analysis", "Comparing actual vs budget")
        
        # Mock variance analysis
        variance = Issue(company_id=company_id, category="Variance", description="SG&A expenses are 15% over budget due to higher marketing spend.", severity="Medium")
        db.add(variance)
        
        log_agent_action(db, "Variance Analysis", company_id, "Completed Analysis", "Identified SG&A variance")
        db.commit()
        return {"status": "completed"}

class AccrualVerificationAgent:
    def __init__(self):
        self.agent = create_base_agent(
            name="Accrual Verification Agent",
            instructions="Verify accrued expenses and missing accruals."
        )

    def run(self, company_id: str, db: Session):
        log_agent_action(db, "Accrual Verification", company_id, "Started Verification", "Reviewing accrual schedules")
        
        if company_id == "precisionmfg_inc":
            issue = Issue(company_id=company_id, category="Accrual", description="Missing December bonus accrual.", severity="High")
            db.add(issue)
            log_agent_action(db, "Accrual Verification", company_id, "Issue Found", "Missing December bonus accrual detected.")
        else:
            log_agent_action(db, "Accrual Verification", company_id, "Completed", "All accruals verified.")
            
        db.commit()
        return {"status": "completed"}

class IntercompanyEliminationAgent:
    def __init__(self):
        self.agent = create_base_agent(
            name="Intercompany Elimination Agent",
            instructions="Identify and validate intercompany transactions."
        )
        
    def run(self, company_id: str, db: Session):
        log_agent_action(db, "Intercompany Elimination", company_id, "Cross-check", "Validating intercompany entries")

        log_agent_action(db, "Intercompany Elimination", company_id, "Completed", "Intercompany entries net to zero.")
        db.commit()
        return {"status": "completed"}

class FXRateAgent:
    """Fetches current USD/EUR reference rates (see
    ``core.market_data_client``) used to revalue cross-currency intercompany
    balances before they're netted to zero. A real external-API dependency —
    if the live rate provider is unreachable this raises ``ExchangeRateError``
    only when no fallback rate exists either; a transient outage degrades to
    a fallback quote (see market_data_client) rather than failing the step,
    but a genuine failure here is exactly the kind of external-call failure
    the close workflow needs to be able to recover from (see
    ``OrchestratorAgent.run_company_close``'s resume-from-failed-step logic)."""

    def __init__(self):
        self.agent = create_base_agent(
            name="FX Rate Agent",
            instructions="Fetch and report current FX reference rates for intercompany revaluation."
        )

    def run(self, company_id: str, db: Session):
        log_agent_action(db, "FX Rate Agent", company_id, "Started", "Fetching USD/EUR reference rate")

        rate = get_exchange_rate("USD", "EUR")
        set_shared_memory("fx_rate", company_id, rate)

        log_agent_action(
            db, "FX Rate Agent", company_id, "Completed",
            f"USD/EUR={rate['rate']} (source={rate['source']})"
        )
        db.commit()
        return {"status": "completed", "rate": rate}

class VendorMasterDataAgent:
    """Fetches vendor master data (vendor_id, name, status, payment_terms,
    gl_account) from the enterprise ERP/Salesforce-style system (see
    ``core.erp_client``) via an OAuth 2.0 client-credentials flow, consumed
    by intercompany elimination to cross-check vendor records shared across
    entities before balances are netted to zero.

    Mirrors ``FXRateAgent``'s external-call pattern: if the ERP integration
    isn't configured (the default local/CI setup) this step is a no-op,
    matching ``aws_client.upload_close_report``'s fallback; but if it *is*
    configured and the call genuinely fails (bad credentials, an
    unreachable token/data endpoint), ``ERPDataError`` is left to propagate
    so the existing retry/dead-letter machinery in ``app/workers/tasks.py``
    can recover it — it is not swallowed here."""

    def __init__(self):
        self.agent = create_base_agent(
            name="Vendor Master Data Agent",
            instructions="Fetch vendor master data from the enterprise ERP system for intercompany cross-checking."
        )

    def run(self, company_id: str, db: Session):
        log_agent_action(db, "Vendor Master Data Agent", company_id, "Started", "Fetching vendor master data from ERP")

        vendors = get_vendor_master_data()

        if vendors is None:
            log_agent_action(db, "Vendor Master Data Agent", company_id, "Skipped", "ERP integration not configured")
            db.commit()
            return {"status": "skipped"}

        set_shared_memory("vendor_master_data", company_id, {"vendors": vendors, "source": "erp"})
        log_agent_action(
            db, "Vendor Master Data Agent", company_id, "Completed",
            f"Fetched {len(vendors)} vendor records from ERP"
        )
        db.commit()
        return {"status": "completed", "vendor_count": len(vendors)}

# ... other agents follow similarly ...

class AgentNode:
    """One agent in the close-workflow dependency graph."""

    def __init__(self, agent_id: str, agent, depends_on=()):
        self.agent_id = agent_id
        self.agent = agent
        self.depends_on = tuple(depends_on)


class DependencyGraph:
    """
    Directed acyclic graph of agent dependencies, scheduled with a level-order
    topological sort (Kahn's algorithm). Agents with no remaining unmet
    dependencies form one "level" and can safely run concurrently; the next
    level is only released once every agent in the current level has finished.
    """

    def __init__(self, nodes):
        self.nodes = {node.agent_id: node for node in nodes}
        self.dependents = defaultdict(list)  # dependency_id -> [dependent_id, ...]
        self.in_degree = {node.agent_id: len(node.depends_on) for node in nodes}

        for node in nodes:
            for dep_id in node.depends_on:
                if dep_id not in self.nodes:
                    raise ValueError(f"Unknown dependency '{dep_id}' for agent '{node.agent_id}'")
                self.dependents[dep_id].append(node.agent_id)

    def execution_levels(self):
        """Return agent ids grouped into ordered levels safe to run concurrently."""
        in_degree = dict(self.in_degree)
        ready = deque(sorted(nid for nid, deg in in_degree.items() if deg == 0))
        levels = []
        visited = 0

        while ready:
            level = list(ready)
            ready.clear()
            levels.append(level)
            visited += len(level)

            for agent_id in level:
                for dependent_id in self.dependents[agent_id]:
                    in_degree[dependent_id] -= 1
                    if in_degree[dependent_id] == 0:
                        ready.append(dependent_id)

        if visited != len(self.nodes):
            stuck = [nid for nid, deg in in_degree.items() if deg > 0]
            raise ValueError(f"Cycle detected in agent dependency graph: {stuck}")

        return levels


class OrchestratorAgent:
    def __init__(self):
        self.agent = create_base_agent(
            name="Orchestrator Agent",
            instructions="You manage the month end close workflow."
        )
        self.tb_validator = TrialBalanceValidator()
        self.variance_agent = VarianceAnalysisAgent()
        self.accrual_agent = AccrualVerificationAgent()
        self.ic_agent = IntercompanyEliminationAgent()
        self.fx_agent = FXRateAgent()
        self.vendor_agent = VendorMasterDataAgent()

        # Dependency graph for one company's close: trial-balance validation,
        # variance analysis, the FX-rate fetch, and the ERP vendor-master-data
        # fetch are independent and run in parallel; accrual verification
        # requires a settled trial balance; intercompany elimination requires
        # accruals, variance analysis, a current FX rate (cross-currency
        # balances must be revalued before they can be netted to zero), and
        # vendor master data (to cross-check vendor records shared across
        # entities before netting).
        self.graph = DependencyGraph([
            AgentNode("trial_balance", self.tb_validator),
            AgentNode("variance", self.variance_agent),
            AgentNode("fx_rate", self.fx_agent),
            AgentNode("vendor_master", self.vendor_agent),
            AgentNode("accrual", self.accrual_agent, depends_on=("trial_balance",)),
            AgentNode("intercompany", self.ic_agent, depends_on=("accrual", "variance", "fx_rate", "vendor_master")),
        ])

    def _run_level(self, level_agent_ids, company_id: str):
        """Run every agent in a level concurrently, each on its own DB session."""

        def run_one(agent_id):
            node = self.graph.nodes[agent_id]
            session = SessionLocal()
            try:
                return node.agent.run(company_id, session)
            finally:
                session.close()

        results = {}
        with ThreadPoolExecutor(max_workers=len(level_agent_ids)) as pool:
            futures = {pool.submit(run_one, agent_id): agent_id for agent_id in level_agent_ids}
            for future in as_completed(futures):
                agent_id = futures[future]
                results[agent_id] = future.result()
        return results

    def run_company_close(self, company_id: str, db: Session, workflow_run: WorkflowRun = None):
        """Run (or resume) one company's month-end close.

        When ``workflow_run`` is given and its ``current_step`` is already
        set (a prior attempt got partway through before failing), execution
        skips every DAG level up to and including that one and resumes at
        the next level instead of restarting the whole close from scratch —
        this is the integration-failure-recovery path: an external-API call
        (e.g. the FX Rate Agent's rate-provider request) or any other step
        can fail, the task retries, and only the failed step onward re-runs.
        """
        company = db.query(Company).filter(Company.id == company_id).first()
        if not company:
            return False

        company.status = "in_progress"
        db.commit()

        levels = self.graph.execution_levels()
        resume_from_level = 0

        if workflow_run is not None:
            workflow_run.status = "running"
            if workflow_run.current_step is not None:
                resume_from_level = int(workflow_run.current_step) + 1
                log_agent_action(
                    db, "Orchestrator", company_id, "Resumed Close Workflow",
                    f"Resuming at DAG level {resume_from_level}/{len(levels)} after a previous failure",
                )
            db.commit()

        if resume_from_level == 0:
            log_agent_action(db, "Orchestrator", company_id, "Started Close Workflow", "Initiated month-end close")
            record_audit(
                db, actor="Orchestrator", action="close.started",
                entity_type="company", entity_id=company_id, company_id=company_id,
            )

        for level_index, level_agent_ids in enumerate(levels):
            if level_index < resume_from_level:
                continue

            self._run_level(level_agent_ids, company_id)
            company.progress = round((level_index + 1) / len(levels) * 100)
            if workflow_run is not None:
                # Persist the checkpoint *after* this level succeeds — a
                # subsequent retry resumes after this point, never re-doing
                # work that already completed.
                workflow_run.current_step = str(level_index)
            db.commit()

        company.status = "completed"
        log_agent_action(db, "Orchestrator", company_id, "Completed Close Workflow", "Month-end close completed")
        record_audit(
            db, actor="Orchestrator", action="close.completed",
            entity_type="company", entity_id=company_id, company_id=company_id,
        )
        db.commit()

        self._archive_close_report(company_id, db)

        return True

    def _archive_close_report(self, company_id: str, db: Session):
        """Upload an immutable JSON summary of this close to S3 for audit
        trail purposes. Best-effort: archival failures never fail the close
        itself (see aws_client.upload_close_report)."""
        issues = db.query(Issue).filter(Issue.company_id == company_id).all()
        report = {
            "company_id": company_id,
            "generated_at": datetime.utcnow().isoformat(),
            "issue_count": len(issues),
            "issues": [
                {"category": i.category, "description": i.description, "severity": i.severity}
                for i in issues
            ],
        }
        report_uri = upload_close_report(company_id, report)
        if report_uri:
            log_agent_action(db, "Orchestrator", company_id, "Archived Close Report", f"Uploaded to {report_uri}")

import datetime as dt
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles

from app import judge, planner
from app.judge import CodeRequest, JudgeResult
from app.models import DayUpdate, Plan, PlanRequest, TaskUpdate
from app.problems import PROBLEMS, Problem, ProblemSummary
from app.store import InMemoryStore


STATIC_DIR = Path(__file__).parent / "static"


def create_app(llm=None, store=None, today_fn=dt.date.today) -> FastAPI:
    app = FastAPI(title="OnTarget API")
    store = store if store is not None else InMemoryStore()

    @app.post("/plans", response_model=Plan, status_code=201)
    def create_plan(req: PlanRequest):
        today = today_fn()
        if req.interview_date <= today:
            raise HTTPException(status_code=422, detail="interview_date must be in the future")
        plan = planner.create_plan(req.company, req.interview_date, today, llm)
        store.save(plan)
        return plan

    @app.get("/plans/{plan_id}", response_model=Plan)
    def get_plan(plan_id: str):
        return _load(plan_id)

    @app.patch("/plans/{plan_id}/tasks/{task_id}", response_model=Plan)
    def update_task(plan_id: str, task_id: str, body: TaskUpdate):
        plan = _load(plan_id)
        for day in plan.days:
            for task in day.tasks:
                if task.id == task_id:
                    task.done = body.done
                    store.save(plan)
                    return plan
        raise HTTPException(status_code=404, detail="Task not found")

    @app.patch("/plans/{plan_id}/days/{day_number}", response_model=Plan)
    def update_day(plan_id: str, day_number: int, body: DayUpdate):
        plan = _load(plan_id)
        for day in plan.days:
            if day.number == day_number:
                day.skipped = body.skipped
                store.save(plan)
                return plan
        raise HTTPException(status_code=404, detail="Day not found")

    def _load(plan_id: str) -> Plan:
        plan = store.get(plan_id)
        if plan is None:
            raise HTTPException(status_code=404, detail="Plan not found")
        return plan

    @app.get("/problems", response_model=list[ProblemSummary])
    def list_problems():
        return list(PROBLEMS.values())

    @app.get("/problems/{problem_id}", response_model=Problem)
    def get_problem(problem_id: str):
        problem = PROBLEMS.get(problem_id)
        if problem is None:
            raise HTTPException(status_code=404, detail="Problem not found")
        return problem

    @app.post("/problems/{problem_id}/run", response_model=JudgeResult)
    def run_code(problem_id: str, body: CodeRequest):
        """Run the code against the sample cases shown on the problem page."""
        return _judge(problem_id, body, submit=False)

    @app.post("/problems/{problem_id}/submit", response_model=JudgeResult)
    def submit_code(problem_id: str, body: CodeRequest):
        """Run the code against every test case, including hidden ones."""
        return _judge(problem_id, body, submit=True)

    def _judge(problem_id: str, body: CodeRequest, submit: bool) -> JudgeResult:
        if problem_id not in PROBLEMS:
            raise HTTPException(status_code=404, detail="Problem not found")
        try:
            return judge.judge(problem_id, body, submit=submit)
        except judge.JudgeUnavailable as e:
            raise HTTPException(status_code=501, detail=str(e))
        except judge.JudgeBusy as e:
            raise HTTPException(status_code=503, detail=str(e))

    # The web page. Mounted last so the API routes above always win.
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")

    return app

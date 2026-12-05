from api.api_core import APIHandler
from api.utils import APIReturn
from globals import Globals


@APIHandler.get("/health", autoauth=False)
def health(headers, query):
    return APIReturn({"status": "ok"})

@APIHandler.get("/jobs/{job_id}")
def get_job(headers, query, job_id):
    if job_id not in Globals.jobs:
        return APIReturn({"error": "job not found"}, 404)
    job = Globals.jobs[job_id]
    if not job.done():
        return APIReturn(None)
    result = job.result()
    del Globals.jobs[job_id]
    return APIReturn(result)

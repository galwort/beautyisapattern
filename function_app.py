import azure.functions as func
import azure.durable_functions as df

from PIL import Image
from base64 import b64decode, b64encode
from cairosvg import svg2png
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from openai import OpenAI
from os import getenv
from logging import getLogger
from pydantic import BaseModel
from requests import get, post, patch


class indexHTML(BaseModel):
    code: str


class SvgCode(BaseModel):
    svg: str


class IconHTML(BaseModel):
    icon: str


app = df.DFApp()
client = OpenAI(timeout=35.0, max_retries=0)
log = getLogger(__name__)
HTTP_TIMEOUT = (5, 10)


def start_generation(stage, conversation, schema):
    log.info("Art refresh: submitting %s", stage)
    shape = schema.model_json_schema()
    shape["additionalProperties"] = False
    response = client.responses.create(
        model="gpt-6.3-astra",
        reasoning={"effort": "max"},
        background=True,
        store=False,
        input=conversation,
        text={"format": {
            "type": "json_schema", "name": schema.__name__,
            "strict": True, "schema": shape,
        }},
    )
    return {"id": response.id, "field": next(iter(shape["properties"]))}


@app.orchestration_trigger(context_name="context")
def run_artwork_step(context: df.DurableOrchestrationContext):
    step = context.get_input()
    job = yield context.call_activity("generate_artwork_step", step)
    expires = context.current_utc_datetime + timedelta(minutes=30)
    poll = {**job, "stage": step["stage"]}
    retry = df.RetryOptions(5000, 3)
    while context.current_utc_datetime < expires:
        result = yield context.call_activity_with_retry("read_artwork_step", retry, poll)
        if result["status"] == "completed":
            return result["value"]
        if result["status"] not in ("queued", "in_progress"):
            raise RuntimeError(f"Model stage {step['stage']} ended: {result['status']}")
        yield context.create_timer(context.current_utc_datetime + timedelta(seconds=20))
    yield context.call_activity("cancel_artwork_step", job["id"])
    raise TimeoutError(f"Model stage {step['stage']} did not complete in 30 minutes")


@app.activity_trigger(input_name="job")
def read_artwork_step(job):
    response = client.responses.retrieve(job["id"])
    if response.status != "completed":
        return {"status": response.status}
    schema = {"code": indexHTML, "icon": IconHTML, "svg": SvgCode}[job["field"]]
    parsed = schema.model_validate_json(response.output_text)
    log.info("Art refresh: %s finished", job["stage"])
    return {"status": "completed", "value": getattr(parsed, job["field"])}


@app.activity_trigger(input_name="response_id")
def cancel_artwork_step(response_id):
    client.responses.cancel(response_id)


@app.timer_trigger(
    schedule="0 0 3 * * *",
    arg_name="myTimer",
    run_on_startup=False,
    use_monitor=False,
)
@app.durable_client_input(client_name="durable")
async def refresh(myTimer: func.TimerRequest, durable: df.DurableOrchestrationClient) -> None:
    day = datetime.now(timezone.utc).date().isoformat()
    instance = await durable.start_new("refresh_artwork", None, day)
    log.info("Art refresh: started %s for %s", instance, day)


@app.orchestration_trigger(context_name="context")
def refresh_artwork(context: df.DurableOrchestrationContext):
    day = date.fromisoformat(context.get_input()).isoformat()
    quote_data = yield context.call_activity("load_art_quote", None)
    quote = quote_data["quote"]
    draft, icon = yield context.task_all([
        context.call_sub_orchestrator("run_artwork_step", {"stage": "draft", "quote": quote}),
        context.call_sub_orchestrator("run_artwork_step", {"stage": "emoji", "quote": quote}),
    ])
    code, svg = yield context.task_all([
        context.call_sub_orchestrator(
            "run_artwork_step", {"stage": "revision", "quote": quote, "draft": draft}
        ),
        context.call_sub_orchestrator("run_artwork_step", {"stage": "svg", "icon": icon}),
    ])
    return (yield context.call_activity_with_retry("publish_artwork", df.RetryOptions(3000, 3), {
        "day": day, "code": code, "svg": svg, **quote_data,
    }))


@app.activity_trigger(input_name="unused")
def load_art_quote(unused):
    log.info("Art refresh: fetching quote")
    quote_response = get(
        "https://api.quotable.kurokeita.dev/api/quotes/random", timeout=HTTP_TIMEOUT
    )
    quote_response.raise_for_status()
    data = quote_response.json()["quote"]
    return {"quote": data["content"], "author": data["author"]["name"]}


@app.activity_trigger(input_name="step")
def generate_artwork_step(step):
    stage = step["stage"]
    if stage == "svg":
        svg_input = f"Please write SVG code for a {step['icon']} icon."
        return start_generation(stage, [{"role": "user", "content": svg_input}], SvgCode)

    quote = step["quote"]
    if stage == "emoji":
        quote_input = (
            "Please respond with one emoji that would best represent the following quote: "
            f'"{quote}"'
        )
        return start_generation(stage, [{"role": "user", "content": quote_input}], IconHTML)

    user_input = (
        "Please create an HTML file using p5, "
        "drawing inspiration from the following quote: "
        f'"{quote}"\n'
        "The output should be animated. "
        "Do not add text in the output. "
        "Avoid making the output interactive. "
        "The favicon is available at https://www.beautyisapattern.com/favicon.ico. "
        "The title of the page should not mention p5, "
        "but should more reference the theme of the quote. "
        "Somewhere on the page, there should be a link to "
        "the archive at https://www.beautyisapattern.com/archive"
    )

    conversation = [{"role": "user", "content": user_input}]
    if stage == "draft":
        return start_generation(stage, conversation, indexHTML)
    if stage == "revision":
        conversation.extend([
            {"role": "assistant", "content": step["draft"]},
            {"role": "user", "content": "You can do better."},
        ])
        return start_generation(stage, conversation, indexHTML)
    raise ValueError(f"Unknown art step: {stage}")


@app.activity_trigger(input_name="art")
def publish_artwork(art):
    github_token = getenv("GITHUB_TOKEN")
    headers = {"Authorization": f"Bearer {github_token}"}
    base_url = "https://api.github.com/repos/galwort/beautyisapattern"
    current_date = art["day"]
    archive_path = f"archive/index_{current_date}.html"
    quote, author, code2, svg = (art[k] for k in ("quote", "author", "code", "svg"))

    log.info("Art refresh: rendering icon and publishing")
    png_data = svg2png(bytestring=svg.encode("utf-8"))

    img = Image.open(BytesIO(png_data))
    ico_buffer = BytesIO()
    img.save(ico_buffer, format="ICO", sizes=[(32, 32)])
    ico_data = ico_buffer.getvalue()

    ref_url = f"{base_url}/git/ref/heads/main"
    ref_response = get(ref_url, headers=headers, timeout=HTTP_TIMEOUT)
    ref_response.raise_for_status()
    commit_sha = ref_response.json()["object"]["sha"]

    commit_url = f"{base_url}/git/commits/{commit_sha}"
    commit_response = get(commit_url, headers=headers, timeout=HTTP_TIMEOUT)
    commit_response.raise_for_status()
    tree_sha = commit_response.json()["tree"]["sha"]

    def create_blob(content):
        blob_url = f"{base_url}/git/blobs"
        blob_data = {"content": content, "encoding": "utf-8"}
        blob_response = post(blob_url, json=blob_data, headers=headers, timeout=HTTP_TIMEOUT)
        blob_response.raise_for_status()
        return blob_response.json()["sha"]

    def create_blob_binary(content):
        blob_url = f"{base_url}/git/blobs"
        blob_data = {
            "content": b64encode(content).decode("utf-8"),
            "encoding": "base64",
        }
        blob_response = post(blob_url, json=blob_data, headers=headers, timeout=HTTP_TIMEOUT)
        blob_response.raise_for_status()
        return blob_response.json()["sha"]

    archive_csv_url = f"{base_url}/contents/archive.csv?ref={commit_sha}"
    archive_csv_response = get(archive_csv_url, headers=headers, timeout=HTTP_TIMEOUT)

    csv_quote = " ".join(quote.splitlines()).replace('"', '""')
    csv_author = " ".join(author.splitlines()).replace('"', '""')
    new_row = f'"{current_date}","{csv_quote}","{csv_author}"'
    if archive_csv_response.status_code == 200:
        archive_csv_content_encoded = archive_csv_response.json()["content"]
        archive_csv_content = b64decode(archive_csv_content_encoded).decode("utf-8")

        lines = archive_csv_content.splitlines()
        header = lines[0]
        data_lines = lines[1:]

        if any(line.startswith(f'"{current_date}"') for line in data_lines):
            log.info("Art refresh: %s is already published", current_date)
            return commit_sha
        newest_date = max((line[1:11] for line in data_lines if line.startswith('"')), default="")
        data_lines.append(new_row)
        data_lines.sort(key=lambda line: line[1:11], reverse=True)
        updated_csv_content = header + "\n" + "\n".join(data_lines) + "\n"
    elif archive_csv_response.status_code == 404:
        newest_date = ""
        updated_csv_content = "Date,Quote,Author\n" + new_row + "\n"
    else:
        archive_csv_response.raise_for_status()

    index_blob_sha = create_blob(code2)
    archive_csv_blob_sha = create_blob(updated_csv_content)
    entries = [
        {"path": archive_path, "mode": "100644", "type": "blob", "sha": index_blob_sha},
        {"path": "archive.csv", "mode": "100644", "type": "blob", "sha": archive_csv_blob_sha},
    ]
    if current_date >= newest_date:
        entries.extend([
            {"path": "index.html", "mode": "100644", "type": "blob", "sha": index_blob_sha},
            {"path": "favicon.ico", "mode": "100644", "type": "blob", "sha": create_blob_binary(ico_data)},
        ])

    tree_url = f"{base_url}/git/trees"
    tree_data = {"base_tree": tree_sha, "tree": entries}
    tree_response = post(tree_url, json=tree_data, headers=headers, timeout=HTTP_TIMEOUT)
    tree_response.raise_for_status()
    new_tree_sha = tree_response.json()["sha"]

    commit_message = "Generate new art"
    commit_data = {
        "message": commit_message,
        "tree": new_tree_sha,
        "parents": [commit_sha],
    }
    new_commit_url = f"{base_url}/git/commits"
    new_commit_response = post(new_commit_url, json=commit_data, headers=headers, timeout=HTTP_TIMEOUT)
    new_commit_response.raise_for_status()
    new_commit_sha = new_commit_response.json()["sha"]

    update_ref_url = f"{base_url}/git/refs/heads/main"
    ref_data = {"sha": new_commit_sha}
    update_response = patch(update_ref_url, json=ref_data, headers=headers, timeout=HTTP_TIMEOUT)
    update_response.raise_for_status()
    log.info("Art refresh: published %s at %s", current_date, new_commit_sha)
    return new_commit_sha

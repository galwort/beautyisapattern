import azure.functions as func
import azure.durable_functions as df

from PIL import Image
from base64 import b64decode, b64encode
from cairosvg import svg2png
from datetime import datetime, timezone
from io import BytesIO
from openai import OpenAI
from os import getenv
from logging import getLogger
from time import monotonic
from pydantic import BaseModel
from requests import get, post, patch


class indexHTML(BaseModel):
    code: str


class SvgCode(BaseModel):
    svg: str


class IconHTML(BaseModel):
    icon: str


app = df.DFApp()
client = OpenAI(timeout=540.0, max_retries=0)
log = getLogger(__name__)
HTTP_TIMEOUT = (5, 10)


def generate(stage, conversation, schema):
    started = monotonic()
    log.info("Art refresh: starting %s", stage)
    result = client.responses.parse(
        model="gpt-6.3-astra",
        reasoning={"effort": "max"},
        store=False,
        input=conversation,
        text_format=schema,
    ).output_parsed
    if result is None:
        raise ValueError(f"No structured output for {stage}")
    log.info("Art refresh: %s finished in %.1fs", stage, monotonic() - started)
    return result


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
    day = context.get_input()
    quote_data = yield context.call_activity("load_art_quote", None)
    quote = quote_data["quote"]
    draft, icon = yield context.task_all([
        context.call_activity("generate_artwork_step", {"stage": "draft", "quote": quote}),
        context.call_activity("generate_artwork_step", {"stage": "emoji", "quote": quote}),
    ])
    code, svg = yield context.task_all([
        context.call_activity(
            "generate_artwork_step", {"stage": "revision", "quote": quote, "draft": draft}
        ),
        context.call_activity("generate_artwork_step", {"stage": "svg", "icon": icon}),
    ])
    return (yield context.call_activity("publish_artwork", {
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
        return generate("SVG icon", [{"role": "user", "content": svg_input}], SvgCode).svg

    quote = step["quote"]
    if stage == "emoji":
        quote_input = (
            "Please respond with one emoji that would best represent the following quote: "
            f'"{quote}"'
        )
        return generate("emoji", [{"role": "user", "content": quote_input}], IconHTML).icon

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
        return generate("art draft", conversation, indexHTML).code
    if stage == "revision":
        conversation.extend([
            {"role": "assistant", "content": step["draft"]},
            {"role": "user", "content": "You can do better."},
        ])
        return generate("art revision", conversation, indexHTML).code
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

    index_blob_sha = create_blob(code2)
    favicon_blob_sha = create_blob_binary(ico_data)

    archive_csv_url = f"{base_url}/contents/archive.csv"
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

        data_lines = [
            line for line in data_lines if not line.startswith(f'"{current_date}"')
        ]

        updated_csv_content = (
            header + "\n" + new_row + "\n" + "\n".join(data_lines) + "\n"
        )
    elif archive_csv_response.status_code == 404:
        updated_csv_content = "Date,Quote,Author\n"
        updated_csv_content += new_row + "\n"
    else:
        archive_csv_response.raise_for_status()

    archive_csv_blob_sha = create_blob(updated_csv_content)

    tree_url = f"{base_url}/git/trees"
    tree_data = {
        "base_tree": tree_sha,
        "tree": [
            {
                "path": "index.html",
                "mode": "100644",
                "type": "blob",
                "sha": index_blob_sha,
            },
            {
                "path": archive_path,
                "mode": "100644",
                "type": "blob",
                "sha": index_blob_sha,
            },
            {
                "path": "archive.csv",
                "mode": "100644",
                "type": "blob",
                "sha": archive_csv_blob_sha,
            },
            {
                "path": "favicon.ico",
                "mode": "100644",
                "type": "blob",
                "sha": favicon_blob_sha,
            },
        ],
    }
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

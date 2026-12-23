import argparse
import os
import re
import datetime
import asyncio
import json
import mimetypes
import shutil
from pathlib import Path
from dotenv import load_dotenv
from google import genai
from google.genai import types
from google.genai import errors
from PyPDF2 import PdfReader
from markdown_pdf import MarkdownPdf, Section
import markdown
from api.auth_module import Authenticator
from api.iclass_api import TronClassAPI
from api.quiz_models import Question, Answer, QuestionType
from api.quiz_engine import (
    parse_questions,
    decide_paper,
    format_paper_canonical,
    format_paper_qa,
    format_paper_detailed_markdown,
)
from api.llm_answerer import answer_paper

# --- Configuration ---
load_dotenv()

SKILLS_DIR = Path("./skills")

GEMINI_API_KEY = os.getenv('GEMINI_API_KEY')
DUE_SOON_DAYS = 1

# 🚫 Add course names here that you want to do manually
BLACKLIST_COURSES = [
    "資安企業實務應用",
    "進階程式設計"
]

# Initialize the new Client
client = None
if GEMINI_API_KEY:
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
    except Exception as e:
        print(f"Failed to initialize Gemini client: {e}")

def get_flash_model_candidates(client: genai.Client | None) -> list[str]:
    env_model = os.getenv('GEMINI_MODEL')
    if env_model:
        env_model = env_model.strip()

    excluded_keywords = {'omni', 'tts', 'live', 'audio', 'embedding', 'robotics', 'imagen', 'computer-use'}

    fallback_candidates = [
        'gemini-3.8-flash',
        'gemini-3.5-flash',
        'gemini-2.5-flash',
        'gemini-2.0-flash',
        'gemini-3.5-flash-lite',
        'gemini-2.5-flash-lite',
        'gemini-1.5-flash',
    ]

    if not client:
        candidates = list(fallback_candidates)
        if env_model:
            if env_model in candidates:
                candidates.remove(env_model)
            candidates.insert(0, env_model)
        return candidates

    def model_sort_key(name: str):
        name_lower = name.lower()
        version_match = re.search(r'gemini-(\d+)(?:\.(\d+))?', name_lower)
        if version_match:
            major = int(version_match.group(1))
            minor = int(version_match.group(2) or 0)
            ver = (major, minor)
        elif 'latest' in name_lower:
            ver = (99, 0)
        else:
            ver = (0, 0)

        # Prefer standard Flash over lite / 8b / nano
        is_lite = any(term in name_lower for term in ['lite', '8b', 'nano'])
        tier = 0 if is_lite else 1

        # Prefer stable release over preview / exp of same version
        is_preview = any(term in name_lower for term in ['preview', 'exp'])
        stability = 0 if is_preview else 1

        # Prefer clean canonical names over timestamped / numbered snapshots
        is_snapshot = bool(re.search(r'-\d{3,8}$', name_lower))
        clean = 0 if is_snapshot else 1

        return (ver, tier, stability, clean, name)

    candidates = []
    try:
        for m in client.models.list():
            name = getattr(m, 'name', str(m)).replace('models/', '')
            name_lower = name.lower()

            if 'flash' in name_lower and not any(k in name_lower for k in excluded_keywords):
                candidates.append(name)

        candidates.sort(key=model_sort_key, reverse=True)
    except Exception as e:
        print(f"⚠️ Could not list models: {e}")

    # Ensure fallback candidates are present
    for fb in fallback_candidates:
        if fb not in candidates:
            candidates.append(fb)

    # Prioritize user-specified model from environment variable if provided
    if env_model:
        if env_model in candidates:
            candidates.remove(env_model)
        candidates.insert(0, env_model)

    return candidates or fallback_candidates


def get_working_flash_model(client: genai.Client | None, candidates: list[str] | None = None) -> str:
    if candidates is None:
        candidates = get_flash_model_candidates(client)

    if not client:
        return candidates[0]

    # Test candidates until one succeeds
    for model_name in candidates:
        try:
            # Silence AFC warning by explicitly setting tools=[] for the pre-flight ping
            client.models.generate_content(
                model=model_name,
                contents="ping",
                config=types.GenerateContentConfig(
                    max_output_tokens=1,
                    tools=[]  # Explicitly disables tool/function check during ping
                )
            )
            print(f"✅ Selected active model: {model_name}")
            return model_name
        except errors.APIError as e:
            if e.code == 429:
                print(f"⏭ Skipping {model_name} (Rate Limited / Quota Exhausted)")
            else:
                print(f"⏭ Skipping {model_name} (Error: {e.code})")
        except Exception:
            continue

    return candidates[0]


model_candidates = get_flash_model_candidates(client)
selected_model_name = get_working_flash_model(client, model_candidates)

SWITCHABLE_HTTP_CODES = {404, 429, 500, 502, 503, 504}


def get_active_model() -> str:
    return selected_model_name


def set_selected_model(new_model: str) -> None:
    global selected_model_name
    if new_model and new_model != selected_model_name:
        selected_model_name = new_model
        print(f"⚡ Active Gemini model switched to: {selected_model_name}")


def _ordered_models() -> list[str]:
    ordered = [selected_model_name]
    for m in model_candidates:
        if m not in ordered:
            ordered.append(m)
    return ordered


def generate_content_with_fallback(contents: str) -> str:
    models = _ordered_models()
    last_exc: Exception | None = None
    for idx, model_name in enumerate(models):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
            )
            if model_name != selected_model_name:
                set_selected_model(model_name)
            return response.text
        except errors.APIError as e:
            last_exc = e
            print(f"⚠️ Gemini call failed on {model_name}: {e}")
            if e.code in SWITCHABLE_HTTP_CODES and idx + 1 < len(models):
                print(f"🔀 Switching model: {model_name} -> {models[idx + 1]} (HTTP {e.code})")
                continue
            raise
    if last_exc:
        raise last_exc
    raise RuntimeError("No Gemini models available.")

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Auto submit selected TronClass homework.')
    parser.add_argument(
        '-u', '--homework',
        nargs='*',
        help='Select homework tasks to process by task id or keywords from the title/course name. If omitted after -u, a list will be shown for index selection.',
        metavar='HOMEWORK'
    )
    return parser.parse_args()


def strip_html(text):
    if not text: return ""
    return re.sub('<[^<]+?>', '', text)


def parse_homework_selection(selection: list[str]) -> tuple[set[int], list[str]]:
    ids = set()
    terms = []
    for value in selection:
        normalized = value.strip()
        if normalized.isdigit():
            ids.add(int(normalized))
        elif normalized:
            terms.append(normalized.lower())
    return ids, terms


def select_homework_by_index(todos: list[dict]) -> list[str]:
    if not todos:
        print("No homework found.")
        return []

    print("Available homework tasks:")
    for idx, item in enumerate(todos, start=1):
        print(f"{idx}. {item.get('title', '<no title>')} (Course: {item.get('course_name', '<no course>')})")

    selection = input("Enter indexes separated by spaces or commas: ").strip()
    if not selection:
        print("No selection entered.")
        return []

    selected_ids = []
    for part in re.split(r'[,\s]+', selection):
        if part.isdigit():
            index = int(part)
            if 1 <= index <= len(todos):
                selected_ids.append(str(todos[index - 1].get('id')))
            else:
                print(f"Index {index} is out of range, ignoring.")
        else:
            print(f"Ignoring invalid index '{part}'.")

    return selected_ids


def is_selected_homework(item: dict, selection: list[str]) -> bool:
    if not selection:
        return True

    selected_ids, selected_terms = parse_homework_selection(selection)
    task_id = item.get('id')
    title = str(item.get('title', '')).lower()
    course_name = str(item.get('course_name', '')).lower()

    if task_id is not None and task_id in selected_ids:
        return True

    for term in selected_terms:
        if term in title or term in course_name:
            return True

    return False


def is_text_file(file_path: str) -> bool:
    mime_type, _ = mimetypes.guess_type(file_path)
    if mime_type:
        return mime_type.startswith('text/') or mime_type in (
            'application/json',
            'application/xml',
            'application/javascript',
            'application/xhtml+xml'
        )
    return file_path.lower().endswith(('.txt', '.md', '.json', '.csv', '.xml', '.html', '.py', '.js', '.css', '.pdf'))

def read_text_file(file_path: str, max_chars: int = 20000) -> str:
    try:
        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
            return f.read(max_chars)
    except Exception:
        return ''

def read_pdf_file(file_path: str, max_chars: int = 20000) -> str:
    try:
        reader = PdfReader(file_path)
        text = []
        for page in reader.pages:
            page_text = page.extract_text()
            if page_text:
                text.append(page_text)
                if sum(len(t) for t in text) >= max_chars:
                    break
        return ''.join(text)[:max_chars]
    except Exception:
        return ''

def extract_file_text(file_path: str, max_chars: int = 20000) -> str:
    if file_path.lower().endswith('.pdf'):
        return read_pdf_file(file_path, max_chars)
    return read_text_file(file_path, max_chars)


def sanitize_course_name(course_name: str) -> str:
    """Convert course name to safe filename, preserving CJK characters"""
    # Replace spaces and common separators with underscores
    name = re.sub(r'[\s/\\:*?"<>|]+', '_', course_name)
    # Remove only truly problematic filesystem characters
    name = re.sub(r'[^\w\u4e00-\u9fff\u3040-\u309f\u30a0-\u30ff-]', '', name)
    return name.lower()


def get_skill_path(course_name: str) -> Path:
    """Get the path to a skill file for a course"""
    safe_name = sanitize_course_name(course_name)
    return SKILLS_DIR / f"skill_{safe_name}.md"


def load_skill(course_name: str) -> str:
    """Load skill instructions for a course, or return empty string if not found"""
    skill_path = get_skill_path(course_name)
    if skill_path.exists():
        try:
            with open(skill_path, 'r', encoding='utf-8') as f:
                return f.read()
        except Exception as e:
            print(f"⚠ Failed to load skill {skill_path}: {e}")
    return ""


def create_default_skill(course_name: str) -> None:
    """Create a default skill file for a course if it doesn't exist"""
    SKILLS_DIR.mkdir(exist_ok=True)
    skill_path = get_skill_path(course_name)
    
    if not skill_path.exists():
        default_skill = f"""# Skill: {course_name}

## Course Strategy
Customize this skill to define how AI should approach homework for **{course_name}**.

## Instructions
- Modify this file to add course-specific guidelines
- Use markdown formatting
- The content will be appended to the homework prompt

## Examples
- Key topics to focus on
- Preferred writing style
- Formatting requirements
- Special emphasis areas

## Tips
- Be specific and detailed
- Reference course materials or textbook chapters
- Include any unique requirements for this course
"""
        try:
            with open(skill_path, 'w', encoding='utf-8') as f:
                f.write(default_skill)
            print(f"✨ Created new skill file: {skill_path}")
        except Exception as e:
            print(f"⚠ Failed to create skill {skill_path}: {e}")


def convert_markdown_to_pdf(markdown_text: str, pdf_path: str) -> bool:
    try:
        pdf = MarkdownPdf(toc_level=2)
        pdf.add_section(Section(markdown_text))
        pdf.save(pdf_path)
        
        file_size = os.path.getsize(pdf_path)
        print(f"✅ PDF generated successfully: {pdf_path} ({file_size} bytes)")
        return True
    except Exception as e:
        print(f"⚠ PDF conversion exception: {e}")
        return False


def clean_tmp_dir(tmp_dir: Path) -> None:
    try:
        if tmp_dir.exists() and tmp_dir.is_dir():
            shutil.rmtree(tmp_dir)
    except Exception as e:
        print(f"⚠ Failed to clean tmp directory {tmp_dir}: {e}")


async def download_course_materials(api: TronClassAPI, course_info: dict, course_name: str, tmp_dir: Path) -> str:
    """Download and read course material files, store in tmp"""
    materials_text = []
    
    if not isinstance(course_info, dict):
        return ''
    
    data = course_info.get('data', [])
    if not isinstance(data, list):
        return ''
    
    # Create course-specific temp directory
    course_tmp = tmp_dir / sanitize_course_name(course_name)
    course_tmp.mkdir(exist_ok=True)
    
    print(f"📚 Downloading course materials for {course_name}...")
    
    for idx, activity in enumerate(data[:3], 1):  # Limit to first 3 activities
        if not isinstance(activity, dict):
            continue
        
        # Extract files from activity
        for ref_key in ('attachments', 'files', 'resources', 'materials'):
            files_list = activity.get(ref_key, [])
            if not isinstance(files_list, list):
                continue
            
            for file_item in files_list:
                if not isinstance(file_item, dict):
                    continue
                
                file_id = file_item.get('reference_id') or file_item.get('file_id') or file_item.get('id')
                file_name = file_item.get('name') or file_item.get('filename', f'file_{idx}')
                
                if not file_id:
                    continue
                
                try:
                    print(f"  📥 Downloading: {file_name}...")
                    file_path = await api.download(file_id)
                    
                    if file_path and os.path.exists(file_path) and is_text_file(file_path):
                        content = extract_file_text(file_path, max_chars=5000)
                        if content:
                            materials_text.append(f"**{file_name}**:\n{content[:1000]}...")
                except Exception as e:
                    print(f"  ⚠ Failed to download {file_name}: {e}")
    
    return '\n\n'.join(materials_text) if materials_text else ''


async def suggest_skill_update(api: TronClassAPI, course_name: str, course_materials: str) -> str:
    """Use AI to check if skill needs updating based on course materials"""
    if not course_materials:
        return ''
    
    current_skill = load_skill(course_name)
    
    prompt = f"""Given the course materials and current skill, suggest updates to the skill if needed.

**Current Skill for {course_name}:**
{current_skill if current_skill else "No skill defined yet"}

**Course Materials Preview:**
{course_materials[:2000]}

Please provide:
1. Key topics/concepts found in materials
2. Suggested additions to the skill
3. Important emphasis areas
4. Any recommended changes

Keep suggestions concise and actionable."""

    try:
        return await asyncio.to_thread(generate_content_with_fallback, prompt)
    except Exception as e:
        print(f"⚠ AI skill suggestion failed: {e}")
        return ''


def summarize_course_info(course_info: dict) -> str:
    if not course_info:
        return ''

    data = course_info.get('data') if isinstance(course_info, dict) else course_info
    if isinstance(data, list):
        titles = [str(item.get('title') or item.get('name') or item.get('course_name', 'Unnamed')) for item in data[:5]]
        return f"Course activity list: {len(data)} items. First activities: {', '.join(titles)}."

    if isinstance(data, dict):
        if 'title' in data or 'name' in data:
            title = data.get('title') or data.get('name')
            return f"Course activity info title: {title}."
        keys = ', '.join(data.keys())
        return f"Course activity info keys: {keys}."

    return str(course_info)

def extract_download_references(activity_data: dict) -> list[dict]:
    refs = []
    if not isinstance(activity_data, dict):
        return refs

    possible_lists = []
    for key in ('attachments', 'files', 'resources', 'materials', 'uploads', 'references'):
        value = activity_data.get(key)
        if isinstance(value, list):
            possible_lists.append(value)
        elif isinstance(value, dict):
            possible_lists.append([value])

    for source in possible_lists:
        for item in source:
            if not isinstance(item, dict):
                continue
            if item.get('reference_id'):
                refs.append({'type': 'reference', 'id': item.get('reference_id'), 'name': item.get('name') or item.get('filename')})
            elif item.get('file_id'):
                refs.append({'type': 'file', 'id': item.get('file_id'), 'name': item.get('name') or item.get('filename')})
            elif item.get('id') and item.get('type') == 'file':
                refs.append({'type': 'file', 'id': item.get('id'), 'name': item.get('name') or item.get('filename')})
            elif item.get('id') and any(k in item for k in ('filename', 'name', 'reference_id')):
                refs.append({'type': 'reference', 'id': item.get('id'), 'name': item.get('name') or item.get('filename')})

    return refs

async def download_files_for_activity(api: TronClassAPI, activity_data: dict) -> str:
    references = extract_download_references(activity_data)
    if not references:
        return ''

    downloaded_texts = []
    for ref in references:
        try:
            if ref['type'] == 'reference':
                print(f"📥 Downloading file reference {ref['id']}...")
                file_path = await api.download(ref['id'])  #sym:download
            else:
                print(f"📥 Downloading file id {ref['id']}...")
                file_path = await api.myfiledownload(ref['id'])

            if file_path and os.path.exists(file_path) and is_text_file(file_path):
                text_content = extract_file_text(file_path)
                if text_content:
                    downloaded_texts.append(f"File {os.path.basename(file_path)} content:\n{text_content}")
        except Exception as e:
            print(f"⚠ Failed to download or read attachment {ref.get('id')}: {e}")

    return '\n\n'.join(downloaded_texts)

async def build_homework_prompt(
    api: TronClassAPI,
    title: str,
    course_name: str,
    task_id: int,
    course_id: int | None,
    description: str,
    tmp_dir: Path,
    interactive_skill: bool = True,
    additional_instructions: str | None = None
) -> str:
    course_summary = ''
    print(f"🔍 Fetching course info for course_id={course_id}...")
    if course_id is not None:
        course_info = await api.get_activities(course_id)  #sym:get_activities
        course_summary = summarize_course_info(course_info)
        
        # Download course materials
        materials = await download_course_materials(api, course_info, course_name, tmp_dir)
        
        # Check if skill needs updating
        if materials:
            print("🤖 Analyzing course materials for skill improvements...")
            suggestions = await suggest_skill_update(api, course_name, materials)
            
            if suggestions:
                print(f"\n💡 AI Skill Suggestions for {course_name}:")
                print("-" * 60)
                print(suggestions)
                print("-" * 60)
                
                # Ask user if they want to update the skill
                if interactive_skill:
                    try:
                        response = input("\n📝 Update skill file with these suggestions? (y/n): ").strip().lower()
                        if response == 'y':
                            skill_path = get_skill_path(course_name)
                            with open(skill_path, 'a', encoding='utf-8') as f:
                                f.write(f"\n\n## AI Suggestions (Updated: {datetime.datetime.now().strftime('%Y-%m-%d')})\n")
                                f.write(suggestions)
                            print(f"✅ Skill file updated: {skill_path}")
                    except Exception as e:
                        print(f"⚠ Failed to update skill: {e}")

    activity_details = await api.get_activitie(task_id)
    raw_description = activity_details.get('data', {}).get('description', '')
    detailed_description = strip_html(raw_description) or description

    file_context = await download_files_for_activity(api, activity_details.get('data', {}))
    file_section = f"\n\nAdditional file contents:\n{file_context}" if file_context else ''

    # Load skill for this course
    skill_content = load_skill(course_name)
    if not skill_content:
        create_default_skill(course_name)
        skill_content = load_skill(course_name)
    
    skill_section = f"\n\nCourse Skill/Strategy:\n{skill_content}" if skill_content else ''

    prompt_parts = [
        f"Course: {course_name}",
        f"Homework title: {title}",
        f"Course info: {course_summary}",
        f"Homework instruction: {detailed_description}",
    ]

    if skill_section:
        prompt_parts.append(skill_section)

    if file_section:
        prompt_parts.append(file_section)

    if additional_instructions:
        prompt_parts.append(f"Additional User Instructions:\n{additional_instructions}")

    prompt_parts.append(
        "Provide a student submission as valid markdown. No emoji, keep answer short, use ZH-TW as main language except for single English words exactly as they appear in the question."
    )

    return '\n\n'.join([part for part in prompt_parts if part])


async def generate_homework_solution(
    api: TronClassAPI,
    item: dict,
    tmp_dir: Path = Path("./tmp"),
    additional_instructions: str | None = None,
    interactive_skill: bool = False
) -> str:
    course_name = item.get('course_name', '').strip()
    title = item.get('title', '')
    task_id = item['id']
    course_id = item.get('course_id') or (item.get('course') or {}).get('id')
    raw_desc = item.get('description') or ''
    description = strip_html(raw_desc)

    prompt = await build_homework_prompt(
        api=api,
        title=title,
        course_name=course_name,
        task_id=task_id,
        course_id=course_id,
        description=description,
        tmp_dir=tmp_dir,
        interactive_skill=interactive_skill,
        additional_instructions=additional_instructions
    )

    return await asyncio.to_thread(generate_content_with_fallback, prompt)


async def submit_homework_solution(
    api: TronClassAPI,
    task_id: int,
    ai_content: str,
    tmp_dir: Path = Path("./tmp")
) -> tuple[bool, str, Path | None]:
    markdown_path = tmp_dir / f"auto_submit_{task_id}.md"
    pdf_path = tmp_dir / f"auto_submit_{task_id}.pdf"
    with open(markdown_path, "w", encoding="utf-8") as f:
        f.write(ai_content)

    converted = await asyncio.to_thread(convert_markdown_to_pdf, ai_content, str(pdf_path))
    if not converted:
        return False, "PDF conversion failed", None

    try:
        print("📤 Uploading PDF...")
        upload_id = await api.upload_file(str(pdf_path))

        if upload_id and not (isinstance(upload_id, dict) and "error" in upload_id) and upload_id != "unable to find file":
            success = await api.submit_homework(task_id, [upload_id])
            if isinstance(success, dict) and "Submission successful" in success:
                return True, f"Successfully submitted (Upload ID: {upload_id})", pdf_path
            elif isinstance(success, (set, tuple, list)) or (isinstance(success, dict) and "error" in str(success)):
                return False, f"Submit failed: {success}", pdf_path
            elif success:
                return True, f"Successfully submitted (Upload ID: {upload_id})", pdf_path
            return False, f"Submit failed: {success}", pdf_path
        else:
            return False, f"Upload failed: {upload_id}", pdf_path
    except Exception as e:
        return False, f"Submission error: {e}", pdf_path


EXAM_LIKE_TYPES = {"exam", "questionnaire"}


async def generate_exam_solution(
    api: TronClassAPI,
    item: dict,
) -> tuple[dict, list[Question], list[Answer], str, str]:
    task_id = item["id"]
    task_type = str(item.get("type") or "exam").lower()
    is_questionnaire = task_type == "questionnaire"
    default_prefix = "Questionnaire" if is_questionnaire else "Exam"
    title = item.get("title", f"{default_prefix} #{task_id}")
    course_name = item.get("course_name", "")

    if is_questionnaire:
        paper_data = await api.get_questionnaire_questions(task_id)
    else:
        paper_data = await api.get_exam_questions(task_id)

    if isinstance(paper_data, dict) and "error" in paper_data:
        raise RuntimeError(paper_data["error"])

    paper_instance_id = paper_data.get("exam_paper_instance_id")
    raw_subjects = paper_data.get("subjects") or []

    questions = parse_questions(raw_subjects)
    if not questions:
        raise RuntimeError(f"No answerable questions found in {task_type} paper.")

    plan = decide_paper(questions)
    answers = await answer_paper(
        client=client,
        model_name=selected_model_name,
        questions=questions,
        pending_questions=list(plan.pending),
        already_decided=list(plan.answers),
        fallback_models=_ordered_models(),
        on_model_switch=set_selected_model,
    )

    canonical_summary = format_paper_canonical(questions, answers)
    qa_list = format_paper_qa(questions, answers)
    combined_summary = f"{canonical_summary}\n\n{qa_list}"
    kind_label = "問卷" if is_questionnaire else "測驗"
    detailed_markdown = format_paper_detailed_markdown(
        title, course_name, questions, answers, kind_label=kind_label
    )

    metadata = {
        "task_type": task_type,
        "exam_paper_instance_id": paper_instance_id,
        "source": plan.source.value,
        "model": selected_model_name,
        "total_questions": len(questions),
        "replayed_count": len(plan.answers),
        "ai_count": len(plan.pending),
    }

    return metadata, questions, answers, combined_summary, detailed_markdown


async def submit_exam_solution(
    api: TronClassAPI,
    task_id: int,
    paper_instance_id: int,
    answers: list[Answer],
    resubmit_for_correct: bool = True,
    task_type: str = "exam",
) -> tuple[bool, str, dict]:
    task_type = str(task_type or "exam").lower()
    is_questionnaire = task_type == "questionnaire"
    subjects_payload = [a.to_payload() for a in answers]

    if is_questionnaire:
        res = await api.submit_questionnaire(task_id, paper_instance_id, subjects_payload)
    else:
        res = await api.submit_exam(task_id, paper_instance_id, subjects_payload, exam_finished=True)

    if isinstance(res, dict) and "error" in res:
        return False, res["error"], res

    submission_id = (res or {}).get("submission_id") or (res or {}).get("id")
    score = (res or {}).get("exam_score") or (res or {}).get("score")
    label = "Questionnaire" if is_questionnaire else "Exam"
    msg = f"{label} submitted successfully!"
    if submission_id is not None:
        msg += f" Submission ID: {submission_id}"
    if score is not None:
        msg += f", Score: {score}"

    # Check for retake and leaked correct answers (exams only)
    if not is_questionnaire and resubmit_for_correct and (res or {}).get("allow_retake_exam") and submission_id:
        try:
            review = await api.get_exam_submission_detail(task_id, submission_id)
            correct_data = (review or {}).get("correct_answers_data", {}).get("correct_answers") or []
            if correct_data:
                fresh_paper = await api.get_exam_questions(task_id)
                fresh_instance_id = fresh_paper.get("exam_paper_instance_id")
                fresh_questions = parse_questions(fresh_paper.get("subjects") or [])
                options_by_sid = {q.subject_id: {o.id for o in q.options} for q in fresh_questions if q.options}
                by_id = {a.subject_id: a for a in answers}

                for c in correct_data:
                    if not isinstance(c, dict):
                        continue
                    sid = int(c.get("subject_id") or 0)
                    base = by_id.get(sid)
                    option_ids = tuple(int(o) for o in (c.get("answer_option_ids") or []))
                    valid = options_by_sid.get(sid)
                    if option_ids and valid and not set(option_ids).issubset(valid):
                        option_ids = ()
                    blanks = tuple(
                        (int(b.get("sort") or 0), str(b.get("content") or "").strip())
                        for b in (c.get("correct_answers") or [])
                        if isinstance(b, dict)
                    )
                    answer_text = str(c.get("answer") or "").strip()
                    by_id[sid] = Answer(
                        subject_id=sid,
                        answer_option_ids=option_ids or (base.answer_option_ids if base else ()),
                        answer_text=answer_text or (base.answer_text if base else ""),
                        blanks=blanks or (base.blanks if base else ()),
                        parent_id=base.parent_id if base else int(c.get("parent_id") or 0),
                        answer_type=base.answer_type if base else "",
                    )
                corrected_subjects = [a.to_payload() for a in by_id.values()]
                second_res = await api.submit_exam(task_id, fresh_instance_id, corrected_subjects, exam_finished=True)
                if not (isinstance(second_res, dict) and "error" in second_res):
                    new_score = (second_res or {}).get("exam_score") or (second_res or {}).get("score")
                    msg += f" (Correct-answer resubmit succeeded! Final Score: {new_score})"
                    return True, msg, second_res
        except Exception as e:
            print(f"⚠️ Auto-resubmit with leaked answers failed: {e}")

    return True, msg, res


async def main():
    args = parse_args()
    tmp_dir = Path("./tmp")
    tmp_dir.mkdir(exist_ok=True)

    auth = Authenticator()
    try:
        session = auth.perform_auth()
        api = TronClassAPI(session, download_dir=tmp_dir)
        print("🔓 Authenticated.")
    except Exception as e:
        print(f"❌ Login failed: {e}")
        return

    data = await api.get_todos()
    todos = data.get('todo_list', [])
    now = datetime.datetime.now(datetime.timezone.utc)

    if args.homework is not None and len(args.homework) == 0:
        args.homework = select_homework_by_index(todos)

    if args.homework:
        print(f"🔎 Selected task filters: {args.homework}")
    elif args.homework is not None:
        print("No task selected. Exiting.")
        return

    for item in todos:
        if not is_selected_homework(item, args.homework or []):
            continue
        course_name = item.get('course_name', '').strip()
        title = item['title']
        task_id = item['id']
        task_type = item.get('type', 'homework')

        # 1. Check Blacklist
        if any(blacklisted in course_name for blacklisted in BLACKLIST_COURSES):
            print(f"🛡 Skipping '{title}' - Course '{course_name}' is on the blacklist.")
            continue

        # 2. Check Deadline (skip if user explicitly selected task via -u)
        end_time_str = item.get('end_time', '')
        if end_time_str:
            due_date = datetime.datetime.fromisoformat(end_time_str.replace('Z', '+00:00'))
            time_remaining = due_date - now
            is_urgent = (0 < time_remaining.days <= DUE_SOON_DAYS)
        else:
            is_urgent = True

        if (args.homework is not None) or is_urgent:
            if task_type in EXAM_LIKE_TYPES:
                is_questionnaire = task_type == 'questionnaire'
                icon = "📋" if is_questionnaire else "🧪"
                label = "Questionnaire" if is_questionnaire else "Exam"
                print(f"\n{icon} Processing {label}: {title} (Course: {course_name})")
                try:
                    meta, questions, answers, summary, details = await generate_exam_solution(api, item)
                    print(f"🤖 {label} AI Answers Summary:\n{summary}")
                    success, msg, _ = await submit_exam_solution(
                        api,
                        task_id,
                        meta["exam_paper_instance_id"],
                        answers,
                        task_type=task_type,
                    )
                    if success:
                        print(f"✅ {msg} for {title}")
                    else:
                        print(f"❌ {msg} for {title}")
                except Exception as e:
                    print(f"❌ {label} processing failed: {e}")
            else:
                print(f"\n📝 Processing Boring Homework: {title} (Course: {course_name})")
                try:
                    ai_content = await generate_homework_solution(
                        api=api,
                        item=item,
                        tmp_dir=tmp_dir,
                        interactive_skill=True
                    )
                    print(f"🤖 AI Generated Content:\n{ai_content[:500]}...")
                except Exception as e:
                    print(f"❌ AI Generation failed: {e}")
                    continue

                success, msg, _ = await submit_homework_solution(api, task_id, ai_content, tmp_dir)
                if success:
                    print(f"✅ {msg} for {title}")
                else:
                    print(f"❌ {msg} for {title}")
        else:
            print(f"😴 Skipping '{title}' (Not urgent).")

if __name__ == "__main__":
    asyncio.run(main())

"""KIWi chat frontend. Start with: python -m streamlit run app.py"""

import base64
import hashlib
import html
import importlib
import re
from time import perf_counter, sleep
from backend.kiwi_logging import logger
from backend.response_format import conversational_reply
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlparse

import streamlit as st

THWS_LOGO = Path(__file__).parent / "frontend" / "images" / "thws_logo.png"
AVATARS = {
    "default": Path(__file__).parent / "frontend" / "images" / "KIWi_Avatar.png",
    "greeting": Path(__file__).parent / "frontend" / "images" / "KIWI_Waving.png",
    "loading": Path(__file__).parent / "frontend" / "images" / "KIWi_Meditating.png",
    "answer": Path(__file__).parent / "frontend" / "images" / "KIWi_Holding_book.png",
}


@st.cache_resource(show_spinner=False)
def load_backend(revision):
    """Refresh imported backend code when its source changes during development."""
    from backend import response_format, rag

    importlib.reload(response_format)
    backend = importlib.reload(rag)
    logger.info("Backend revision %s loaded", revision[:12])
    return backend.answer


def backend_revision():
    root = Path(__file__).parent
    return hashlib.sha256(
        (root / "backend" / "rag.py").read_bytes() + (root / "backend" / "response_format.py").read_bytes()
    ).hexdigest()


def save_reply(reply):
    st.session_state.messages.append(reply)
    st.session_state.chats[st.session_state.active_chat] = {
        "title": st.session_state.messages[0]["content"],
        "messages": st.session_state.messages,
    }


def finish_title_transition(started):
    """Keep fast responses from replacing the animated header mid-transition."""
    if started is not None:
        remaining = 1.4 - (perf_counter() - started)
        if remaining > 0:
            sleep(remaining)

st.set_page_config(
    page_title="KIWi | THWS CampusPortal",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(f"<style>{(Path(__file__).parent / 'frontend' / 'kiwi.css').read_text(encoding='utf-8')}</style>", unsafe_allow_html=True)

st.session_state.setdefault("messages", [])
st.session_state.setdefault("chats", {})
st.session_state.setdefault("active_chat", uuid4().hex)


def select_chat(chat_id):
    st.session_state.active_chat = chat_id
    st.session_state.messages = st.session_state.chats[chat_id]["messages"]


def new_chat():
    st.session_state.messages = []
    st.session_state.active_chat = uuid4().hex


with st.sidebar:
    with st.container(key="kiwi_navigation"):
        with st.container(key="kiwi_nav_top"):
            logo_data = base64.b64encode(THWS_LOGO.read_bytes()).decode("ascii")
            st.markdown(
                f'<div class="kiwi-nav-brand"><img src="data:image/png;base64,{logo_data}" '
                'alt="THWS"><span>CampusPortal assistant</span></div>',
                unsafe_allow_html=True,
            )
            st.button("New chat", icon=":material/edit_square:", key="sidebar_new_chat",
                      use_container_width=True, on_click=new_chat)
        with st.container(key="kiwi_nav_history"):
            st.markdown('<div class="kiwi-history-label">Conversations</div>', unsafe_allow_html=True)
            if not st.session_state.chats:
                st.markdown('<div class="kiwi-history-empty">No conversations yet.<br>Start by asking KIWi a question.</div>', unsafe_allow_html=True)
            for chat_id, chat in reversed(list(st.session_state.chats.items())):
                label = chat["title"].replace("\n", " ")
                st.button(
                    label, key=f"chat_{chat_id}",
                    icon=":material/chat_bubble_outline:",
                    type="primary" if chat_id == st.session_state.active_chat else "secondary",
                    use_container_width=True, on_click=select_chat, args=(chat_id,),
                )
        st.markdown('<div class="kiwi-nav-footer"><strong>KIWi</strong><span>KI-Wissensassistenz</span></div>', unsafe_allow_html=True)

title_slot = st.empty()


def render_title(mode):
    avatar_html = ""
    if mode == "welcome":
        image_data = base64.b64encode(AVATARS["default"].read_bytes()).decode("ascii")
        avatar_html = (
            f'<img class="kiwi-title-avatar" src="data:image/png;base64,{image_data}" '
            'alt="KIWi">'
        )
    title_slot.markdown(
        f'<div class="kiwi-chat-title kiwi-title-{mode}">'
        + avatar_html +
        '<h1><span class="kiwi-name-orange" style="color:#ff6b00">KI-WI</span>'
        '<span class="kiwi-name-navy" style="color:#142d4e">ssensassistenz</span></h1></div>',
        unsafe_allow_html=True,
    )


render_title("compact" if st.session_state.messages else "welcome")


def render_message(message):
    """Keep each answer and its numbered retrieval sources together."""
    state = message.get("avatar", "default" if message.get("error") else "answer")
    avatar = str(AVATARS.get(state, AVATARS["default"])) if message["role"] == "assistant" else None
    with st.chat_message(message["role"], avatar=avatar):
        role_class = "assistant" if message["role"] == "assistant" else "user"
        st.markdown(f'<span class="kiwi-role-{role_class}"></span>', unsafe_allow_html=True)
        answer_text = message["content"]
        for source in message.get("sources", []):
            source_url = source.get("source_url", "")
            if source_url:
                answer_text = re.sub(
                    rf"\[[^\]]*\]\({re.escape(source_url)}\)",
                    "",
                    answer_text,
                )
        # Keep source links inside a dropdown and renumber unique URLs in order.
        if message["role"] == "assistant" and message.get("sources"):
            sources = message["sources"]
            cited_numbers = list(dict.fromkeys(
                int(number) for number in re.findall(r"\[(\d+)\]", answer_text)
            ))
            candidate_sources = [
                (number, sources[number - 1])
                for number in cited_numbers
                if 1 <= number <= len(sources)
            ]
            candidate_sources.extend(
                (number, source)
                for number, source in enumerate(sources, 1)
                if number not in cited_numbers
            )

            unique_sources = []
            seen_source_links = set()
            source_number_map = {}
            url_number_map = {}
            for original_number, source in candidate_sources:
                source_url = source.get("source_url", "")
                parsed_source_url = urlparse(source_url)
                if parsed_source_url.scheme not in {"http", "https"} or not parsed_source_url.netloc:
                    continue
                if source_url in seen_source_links:
                    source_number_map[original_number] = url_number_map[source_url]
                    continue
                if len(unique_sources) == 3:
                    continue
                seen_source_links.add(source_url)
                display_number = len(unique_sources) + 1
                unique_sources.append((display_number, source))
                source_number_map[original_number] = display_number
                url_number_map[source_url] = display_number

            # Map duplicate source passages to the same displayed citation number.
            for original_number, source in enumerate(sources, 1):
                source_url = source.get("source_url", "")
                if original_number not in source_number_map and source_url in url_number_map:
                    source_number_map[original_number] = url_number_map[source_url]

            answer_text = re.sub(
                r"\[(\d+)\]",
                lambda match: f"[{source_number_map.get(int(match.group(1)), int(match.group(1)))}]",
                answer_text,
            )

        st.markdown(answer_text.strip())
        if message["role"] == "assistant" and message.get("sources"):

            if unique_sources:
                with st.expander("Sources"):
                    st.markdown(
                        "<style>"
                        ".kiwi-source-link { color: inherit !important; text-decoration: none; }"
                        ".kiwi-source-link:hover { color: #1f77b4 !important; text-decoration: underline; }"
                        "</style>",
                        unsafe_allow_html=True,
                    )
                    for number, source in unique_sources:
                        source_name = (
                            source.get("section")
                            or source.get("topic")
                            or source.get("source")
                            or "Source"
                        )
                        link = html.escape(source["source_url"], quote=True)
                        label = html.escape(source_name)
                        st.markdown(
                            f'[{number}] <a class="kiwi-source-link" href="{link}" '
                            f'target="_blank" rel="noopener noreferrer">{label}</a>',
                            unsafe_allow_html=True,
                        )
        # Previous directly displayed source links, retained for reference:
        # for source in unique_sources:
        #     source_name = source.get("source") or "Source"
        #     st.markdown(f"[{source_name}]({source['source_url']})")
        # Previous separate-name and button display, retained for reference:
        # for source in unique_sources:
        #     st.markdown(source.get("source") or "Source")
        #     st.link_button("Open source", source["source_url"])
        # Previous primary source display, retained for reference:
        # if message["role"] == "assistant" and message.get("sources"):
        #     primary = message["sources"][0]
        #     source_url = primary.get("source_url", "")
        #     parsed_source_url = urlparse(source_url)
        #     if parsed_source_url.scheme in {"http", "https"} and parsed_source_url.netloc:
        #         source_label = primary.get("section") or primary.get("source") or "Open source"
        #         st.link_button(f"Source: {source_label}", source_url)
        if message.get("error"):
            st.error("Check that Ollama is running, the configured models are installed, and the knowledge index is ready. Then submit your question again.")
        # Previous list of every retrieved source, retained for reference:
        # if message.get("sources"):
        #     with st.expander("Sources"):
        #         for number, source in enumerate(message["sources"], 1):
        #             st.write(f"[{number}] {source['source']}")
        #             url = source.get("source_url", "")
        #             parsed = urlparse(url)
        #             if parsed.scheme in {"http", "https"} and parsed.netloc:
        #                 st.link_button("Open source", url)
        #             if number < len(message["sources"]):
        #                 st.divider()
        # Previous detailed passage display, retained for reference:
        # if message.get("sources"):
        #     with st.expander("Sources and retrieved passages"):
        #         for number, source in enumerate(message["sources"], 1):
        #             st.write(f"[{number}] {source['source']}")
        #             details = [f"Record: {source['record_id']}"]
        #             if source.get("section"):
        #                 details.append(source["section"])
        #             if source.get("source_last_verified"):
        #                 details.append(f"Verified: {source['source_last_verified']}")
        #             st.caption(" · ".join(details))
        #             url = source.get("source_url", "")
        #             parsed = urlparse(url)
        #             if parsed.scheme in {"http", "https"} and parsed.netloc:
        #                 st.link_button("Open source", url)
        #             st.text(source["text"])
        #             if number < len(message["sources"]):
        #                 st.divider()


for message in st.session_state.messages:
    render_message(message)

# A single top-level input stays pinned to the bottom in both views.
question = st.chat_input("Message KIWi…", key="chat_input")

if question and question.strip():
    title_transition_started = None
    if not st.session_state.messages:
        render_title("shrinking")
        title_transition_started = perf_counter()
        # Finish the title transition before showing the conversation pose.
        finish_title_transition(title_transition_started)
        render_title("compact")
    question = question.strip()
    request_id = uuid4().hex[:8]
    request_started = perf_counter()
    logger.info("Request %s received (%d characters); showing loading animation", request_id, len(question))
    user_message = {"role": "user", "content": question}
    st.session_state.messages.append(user_message)
    render_message(user_message)

    social = conversational_reply(question)
    if social:
        save_reply({"role": "assistant", **social})
        logger.info("Request %s: social message answered without retrieval", request_id)
        finish_title_transition(title_transition_started)
        st.rerun()

    pending = st.empty()
    # Browser-side animation continues while the synchronous RAG call runs.
    # A fresh element starts the five-second message timer for each request.
    logo_data = base64.b64encode(AVATARS["loading"].read_bytes()).decode("ascii")
    pending.markdown(f'''
        <div class="kiwi-loading" role="status" aria-live="polite">
            <div class="kiwi-loading-avatar">
                <img src="data:image/png;base64,{logo_data}" alt="KIWi">
            </div>
            <div class="kiwi-loading-bubble">
                <div class="kiwi-loading-labels">
                    <span class="kiwi-loading-initial">KIWi is looking that up for you</span>
                    <span class="kiwi-loading-long">Hang tight, KIWi is at work</span>
                </div>
                <div class="kiwi-typing-dots" aria-hidden="true">
                    <i></i><i></i><i></i>
                </div>
            </div>
        </div>
    ''', unsafe_allow_html=True)

    try:
        logger.info("Request %s: loading backend", request_id)
        # Load on demand so the interface also opens before backend setup.
        # Importing rag does not start its guarded terminal input loop.
        answer = load_backend(backend_revision())

        text, hits = answer(question, history=st.session_state.messages[:-1])
        reply = {"role": "assistant", "content": text, "sources": hits, "avatar": "answer"}
        logger.info("Request %s completed in %.2fs; displaying response", request_id, perf_counter() - request_started)
    except Exception:
        logger.exception("Request %s failed after %.2fs", request_id, perf_counter() - request_started)
        reply = {
            "role": "assistant",
            "content": "I couldn't complete this request. Please try again once the service is ready.",
            "error": True,
        }
    finally:
        pending.empty()

    save_reply(reply)
    finish_title_transition(title_transition_started)
    st.rerun()

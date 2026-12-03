import os
import json
from datetime import datetime, timezone
from typing import Dict, List, Optional


class LocalMemoryManager:
    """Local JSON-backed memory store replacing Hindsight Cloud."""

    def __init__(self, base_dir: Optional[str] = None):
        if base_dir is None:
            base_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory_store")
        self.base_dir = base_dir
        os.makedirs(self.base_dir, exist_ok=True)

    def _user_file(self, user_id: str) -> str:
        safe_id = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in user_id)
        return os.path.join(self.base_dir, f"{safe_id}.json")

    def _load_user_data(self, user_id: str) -> Dict:
        path = self._user_file(user_id)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {
            "user_id": user_id,
            "profile_markdown": "",
            "preferences": "No preferences recorded yet.",
            "documents": {},
            "events": []
        }

    def _save_user_data(self, user_id: str, data: Dict) -> None:
        path = self._user_file(user_id)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    async def initialize_bank(self) -> None:
        """Ensures local memory directory exists."""
        os.makedirs(self.base_dir, exist_ok=True)

    async def retain_memory(
        self,
        content: str,
        doc_id: str,
        context: str,
        tags: List[str],
        user_id: Optional[str] = None
    ) -> Dict:
        """Retains or updates a memory document locally by doc_id."""
        if not user_id:
            for tag in tags:
                if tag.startswith("userId:"):
                    user_id = tag.split("userId:", 1)[1]
                    break
        if not user_id:
            user_id = "default"

        data = self._load_user_data(user_id)
        now = datetime.now(timezone.utc).isoformat()

        if doc_id == f"{user_id}_onboarding_static" or context == "user_profile":
            data["profile_markdown"] = content

        data["documents"][doc_id] = {
            "content": content,
            "context": context,
            "tags": tags,
            "updated_at": now
        }

        if context in ("user_application_activity", "pipeline_completion"):
            # Upsert event by doc_id
            events = [e for e in data.get("events", []) if e.get("doc_id") != doc_id]
            events.append({
                "doc_id": doc_id,
                "content": content,
                "context": context,
                "tags": tags,
                "timestamp": now
            })
            data["events"] = events
            data["preferences"] = self._derive_preferences(events)

        self._save_user_data(user_id, data)
        return {"status": "retained", "doc_id": doc_id}

    def _derive_preferences(self, events: List[Dict]) -> str:
        """Builds a concise preference summary from recorded application events."""
        apply_events = [e for e in events if e.get("context") == "user_application_activity"]
        if not apply_events:
            return "No preferences recorded yet."

        remote_count = sum(1 for e in apply_events if "Remote: True" in e.get("content", ""))
        onsite_count = len(apply_events) - remote_count
        startup_count = sum(1 for e in apply_events if "Startup: True" in e.get("content", ""))
        established_count = len(apply_events) - startup_count

        recent = [e.get("content", "") for e in apply_events[-5:]]
        lines = [
            f"Recorded {len(apply_events)} application(s): {remote_count} remote, {onsite_count} on-site/hybrid; "
            f"{startup_count} early-stage/startup, {established_count} established.",
            "Recent activity:",
            *[f"- {item}" for item in recent]
        ]
        return "\n".join(lines)

    async def get_profile_document(self, user_id: str) -> str:
        """Returns the stored onboarding markdown profile for the user."""
        data = self._load_user_data(user_id)
        if data.get("profile_markdown"):
            return data["profile_markdown"]
        doc = data.get("documents", {}).get(f"{user_id}_onboarding_static")
        if doc:
            return doc.get("content", "")
        return ""

    async def recall_memories(
        self,
        query: str,
        tags: List[str],
        max_tokens: int = 10000,
        user_id: Optional[str] = None
    ) -> List[str]:
        """Returns stored memory blocks matching the user."""
        if not user_id:
            for tag in tags:
                if tag.startswith("userId:"):
                    user_id = tag.split("userId:", 1)[1]
                    break
        if not user_id:
            return []

        data = self._load_user_data(user_id)
        results: List[str] = []
        if data.get("profile_markdown"):
            results.append(data["profile_markdown"])
        for doc_id, doc in data.get("documents", {}).items():
            if doc_id == f"{user_id}_onboarding_static":
                continue
            content = doc.get("content")
            if content:
                results.append(content)
        return results

    async def create_user_mental_model(self, user_id: str) -> Dict:
        """Ensures the user's preference profile is initialized."""
        data = self._load_user_data(user_id)
        if not data.get("preferences"):
            data["preferences"] = "No preferences recorded yet."
            self._save_user_data(user_id, data)
        return {"id": f"{user_id}-preferences", "content": data["preferences"]}

    async def fetch_user_mental_model(self, user_id: str) -> str:
        """Fetches the user's recorded preference summary."""
        data = self._load_user_data(user_id)
        return data.get("preferences") or "No preferences recorded yet."

    async def refresh_user_mental_model(self, user_id: str) -> Dict:
        """Recomputes preference summary from stored application events."""
        data = self._load_user_data(user_id)
        data["preferences"] = self._derive_preferences(data.get("events", []))
        self._save_user_data(user_id, data)
        return {"id": f"{user_id}-preferences", "content": data["preferences"]}

    async def close(self) -> None:
        """No-op for local storage compatibility."""
        return None

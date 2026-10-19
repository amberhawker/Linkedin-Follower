import re, csv
from pathlib import Path
from stagehand import Stagehand, local_browser
from pydantic import BaseModel, Field
import asyncio


from typing import Optional, Union, List

from linkedin_follower.hatz import HatzAdapter

class ConnectionStatus(BaseModel):
    """Schema for LinkedIn connection status extraction."""
    is_connected_or_pending: bool = Field(description="true if button now says Pending, 1st, or invitation was sent")
    hit_limit: bool = Field(description="true if weekly invitation limit modal or email verification popped up")
    action_taken: str = Field(description="sent_request, already_connected, hit_limit, or failed")

class BrowserDriver:
    def __init__(self, hatz, suceed_list):
        self.hatz = hatz
        self.suceed_list = suceed_list


    async def browser_time(self, url_source, stop_event: Optional[asyncio.Event] = None):
        success_list = []

        if isinstance(url_source, dict):
            queue = asyncio.Queue()
            for u, n in url_source.items():
                queue.put_nowait((u, n))
            queue.put_nowait(None)
        elif isinstance(url_source, list):
            queue = asyncio.Queue()
            for item in url_source:
                if isinstance(item, tuple):
                    queue.put_nowait(item)
                else:
                    queue.put_nowait((item, ""))
            queue.put_nowait(None)
        else:
            queue = url_source

        browser = None
        print("Launching local Chrome browser...", flush=True)
        try:
            profile_dir = Path("./data/chrome_profile")
            profile_dir.mkdir(parents=True, exist_ok=True)
            browser = await local_browser.launch(headless=False, user_data_dir=str(profile_dir))
        except Exception as e:
            print(f"Failed to launch Chrome: {e}", flush=True)
            if stop_event:
                stop_event.set()
            return []

        try:
            print("Creating Stagehand session...", flush=True)
            stagehand = await Stagehand.create(
                browser=browser,
                model=self.hatz.hatz_llm_generate,
            )
            print("Opened stagehand & browser", flush=True)
            try:
                pages = await browser.context.pages()
                page = pages[0] if pages else await browser.context.new_page()

                while True:
                    if stop_event and stop_event.is_set():
                        break

                    item = await queue.get()
                    if item is None:
                        queue.task_done()
                        break

                    orig_url, name = item

                    try:
                        if not re.search(r"linkedin\.com/in/", orig_url, re.IGNORECASE):
                            print(f"Skipping URL: {orig_url}")
                            continue

                        target_url = re.sub(r"https?://[a-z]{2}\.linkedin\.com", "https://linkedin.com", orig_url)
                        print(f"Reformatted url: {target_url}")
                        print(f"Navigating to {target_url}...", flush=True)
                        await page.goto(target_url)
                        await asyncio.sleep(2)  # let LinkedIn's SPA fully settle
                        attempts = 0
                        while True:
                            if attempts >= 5:
                                print(f"URL: {target_url}, Name: {name} has FAILED.")
                                break

                            act_result = await stagehand.act("""
                                goal: send a LinkedIn connection request to this profile.

                                CRITICAL PRIORITIES (follow from top to bottom):
                                1. IF AN INVITATION MODAL IS CURRENTLY OPEN ("You can customize this invitation" or "Add a note to your invitation"):
                                - Click "Send without a note" (or "Send" / "Send now").
                                - NEVER click "Cancel", the "X" close button, or click outside the modal.
                                - Do NOT click "Add a note".
                                2. IF A POPUP DEMANDS AN EMAIL ADDRESS OR SAYS WEEKLY INVITATION LIMIT REACHED:
                                - Click "Cancel" or "Close".
                                3. IF THE PROFILE ALREADY SHOWS "Pending" OR "1st":
                                - Do not take any action.
                                4. IF A DROPDOWN MENU IS CURRENTLY OPEN (from clicking 'More' or '...'):
                                - Click the "Connect" option from the menu.
                                5. IF A DIRECT "Connect" BUTTON IS VISIBLE IN THE MAIN PROFILE HEADER:
                                - Click the primary "Connect" button.
                                6. IF NO "Connect" BUTTON IS VISIBLE IN THE HEADER:
                                - Click "More" or "..." in the profile header to open the dropdown menu.
                                7. UNRELATED POPUPS ONLY:
                                - If a bottom-right chat drawer or cookie banner is in the way, minimize or dismiss it. NEVER dismiss the invitation modal.
                                8. DO NOT click "Follow", "Message", or "Endorse".
                                """)
                            print(f"  [Attempt {attempts + 1}] Act: {act_result.data.action_description} (success={act_result.data.success})", flush=True)

                            await asyncio.sleep(2)  # allow modal / button transition to render

                            status = await stagehand.extract(
                                "determine the connection status of this profile right now",
                                ConnectionStatus,
                            )
                            print(f"  [Attempt {attempts + 1}] Status: connected/pending={status.data.is_connected_or_pending}, action={status.data.action_taken!r}, limit={status.data.hit_limit}", flush=True)

                            attempts += 1
                            if status.data.hit_limit:
                                print("hit weekly limit / email requirement, stopping run")
                                if stop_event:
                                    stop_event.set()
                                return success_list
                            elif status.data.is_connected_or_pending:
                                print(f"connection request sent successfully to {name}")
                                self.write_succeeded([name])
                                success_list.append(orig_url)
                                break
                    except Exception as e:
                        print(f"Exception occured while processing {orig_url}: {e}")
                    finally:
                        queue.task_done()
            except Exception as e:
                print(f"Exception occured: {e}")
            finally:
                print("Closing stagehand", flush=True)
                await stagehand.close()
        except Exception as e:
            print(f"Stagehand error: {e}", flush=True)
        finally:
            if stop_event:
                stop_event.set()
            print("Closing browser", flush=True)
            if browser:
                await browser.close()
            return success_list

    def suceedlist_exists(self):
        return Path(self.suceed_list).exists()

    def write_succeeded(self, names):
        target_path = Path(self.suceed_list)
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            mode = "a" if target_path.exists() else "w"
            with open(target_path, mode, newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                for item in names:
                    writer.writerow([item])
        except Exception as e:
            print(f"Error writing to succeed list ({target_path}): {e}")

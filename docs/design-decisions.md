# Design decisions

What the engine does on purpose, and the tests that hold it there. Written for 0.1.53.
When another document here disagrees with this one, this one is right and the other needs fixing.

## Changing a decision

A change to what a decision says needs all of this in one change:

1. The owner's explicit approval, named with its date in the new record. A request to fix a bug or add a feature is not approval to change a decision.
2. A new record with its own ID. The old one keeps its ID, moves to "Superseded" and names its successor.
3. The code, the documents and the tests together. A test of a refusal is replaced only by one that shows the new behaviour is safe.

"Owner" is followed by exactly what the owner decided, and when. Everything else in that record, and every record marked "engineering rule", is how the engine was built to meet a goal. The owner was not asked about it separately, and a record says so where a rule was derived from an owner decision.
`mcp-server/tests/test_design_decisions.py` fails when a decision has no ID, status or test, or names a test that is gone.

## Accepted

### ENGINE-ONE-TOOL

- **Status:** owner, 2026-11-03: `run` is the only tool. The shapes and modes below are an engineering rule.
- **Decision:** the server offers the model one tool, `run(code: str)`. There are no other tools, no resources, no resource templates and no prompts. New ability is a documented `fl` method.
  - **Input:** an object with one required string, `code`.
  - **Success:** `outcome` (`ok`, `error`, `interrupted` or `kernel_lost`), `stdout`, `result` or `traceback`, `actions`, `images`, `audio`. Pictures and requested audio also come as native MCP content.
  - **Failure of the call itself:** an MCP `isError` result whose text is `{status, error, message, fix, retryable, candidates}`.
  - **Modes:** `--workspace-only` offers the same tool with no FL session behind it. A trial FL is not offered `fl.save`.
- **Why:** the earlier set of separate tools (`get_scene`, `check`, `render`, workspace tools) made the model choose between overlapping ways to do one job.
- **Holds when:** a real MCP client lists exactly this, in every mode.
- **Tests:** `test_design_decisions.py::test_a_client_is_offered_run_and_nothing_else`, `test_server.py::test_the_model_sees_one_tool`, `test_contract.py::test_checked_in_contract_is_current`, `test_contract.py::test_tool_error_reaches_an_mcp_client_as_parseable_is_error`, `test_manual.py::test_every_public_sdk_member_is_in_the_index_once`, `test_manual.py::test_a_trial_fl_is_not_offered_saving`

### ENGINE-HOST-REQUESTS

- **Status:** engineering rule.
- **Decision:** a desktop app that hosts the engine has two requests the model is not told about. It calls `run` with `_meta["origamiresearch.co/project_session"]`, the opaque key Doctor gave it for the open song, and the code exactly `fl.save()` or `fl.require_saved()`. No Python runs. Success carries `_meta["origamiresearch.co/saved_song"]` = `{saved: true, path, size, modified_ns}`, checked in FL during that call. Any other code with the key is an error. After the first save, every `run` without the key carries `_meta["origamiresearch.co/song_changed"]` in its reply: `true` when the song has a change since that save that `fl` has no record of making, `false` when FL says it has none. Without FL's answer, or when FL's count began again since the save, the reply carries neither, and an app takes that as not known. The model is not told. The command-line programs (`fl-mcp-install`, `fl-mcp-doctor` and the others) are for people and apps, not tools for the model.
- **Why:** an app that keeps copies of a song has to know which file FL has open. A model's code must not be able to forge that answer. An app whose model answers one message in several runs has to know after each one whether to go on.
- **Holds when:** the reply names the file as it is on disk, or the call is an error and writes nothing.
- **Tests:** `test_server.py::test_desktop_checkpoint_receipt_is_trusted_and_local`, `test_server.py::test_desktop_restores_only_over_a_song_with_nothing_unsaved`, `test_server.py::test_explicit_null_checkpoint_cannot_run_as_a_cell`, `test_server.py::test_the_app_not_the_model_is_told_whether_the_song_changed`, `test_stop_on_change.py::test_an_app_is_told_after_every_run_whether_the_song_has_a_change_fl_did_not_make`, `test_stop_on_change.py::test_an_app_is_told_of_a_change_made_during_the_last_edit`, `test_stop_on_change.py::test_an_app_is_never_told_no_when_fl_could_not_say`, `test_design_decisions.py::test_a_client_is_offered_run_and_nothing_else`

### ENGINE-NO-UNDO

- **Status:** owner, 2026-12-27: stop trying to make the model's Undo safe and ship without it. How it is refused is an engineering rule. Supersedes ENGINE-MODEL-UNDO.
- **Decision:** the engine never takes a change back. It does not use FL's Undo, send its keyboard shortcut, write an opposite edit, clean up a draft or put a song file back. `fl.undo()` and `fl.draft()` always raise, before FL is asked anything, and the text the model gets does not offer them. FL's Undo history belongs to the user, who presses Undo in FL.
- **Why:** FL does not say who made its newest undo step. A note drawn by hand between two calls can be the newest step, and an Undo meant for the model's edit removes it.
- **Not Undo:** a solo render mutes channels and puts the mutes back, and `fl.audition` puts back its own channel's notes while the roll still holds its phrase. Both are the engine's own temporary steps for listening.
- **Holds when:** no call reaches one of FL's undo commands, and no text offers the model an undo.
- **Tests:** `test_sdk.py::test_undo_and_draft_raise_before_the_session_or_the_block_does_anything`, `test_song_change.py::test_no_run_can_take_changes_back_whatever_song_fl_has_now`, `test_design_decisions.py::test_nothing_in_the_engine_asks_fl_to_undo`, `test_design_decisions.py::test_no_text_offers_the_model_an_undo`

### ENGINE-STOP-ON-CHANGE

- **Status:** engineering rule, derived from ENGINE-NO-UNDO: what cannot be taken back must not be built on by mistake.
- **Decision:** when the song changed since `fl` last looked and `fl` has no record of making the change, the next edit is refused before it reaches FL, and so is every later edit of that run. In an app that saves the song before each of its user's messages, the stop lasts for the rest of the message, however many runs the model answers it in. The error is not retryable. It says earlier changes may still be in the song, leaves Undo to the user and asks for a fresh read, in a new run, before the next edit the user asks for. Where the notes cannot be read, as on a trial after a change by hand, the refusal names the reads that still work. It never says that the user made the change, because the engine cannot know that. Notes that are not the ones the model read stop it with the same advice.
- **Why:** continuing would build on, or overwrite, something the user just did.
- **Holds when:** the second of two edits with a change by hand between them never reaches FL, even when the code catches the first error, and no other run of the same message in an app sends one either.
- **Tests:** `test_stop_on_change.py::test_a_change_between_two_edits_of_a_run_stops_the_second`, `test_stop_on_change.py::test_code_that_catches_the_refusal_still_edits_nothing`, `test_stop_on_change.py::test_after_the_stop_only_a_new_run_that_reads_first_edits`, `test_stop_on_change.py::test_a_change_between_runs_has_to_be_read_first`, `test_stop_on_change.py::test_a_change_during_a_message_of_an_apps_user_stops_its_edits_until_the_next_message`, `test_stop_on_change.py::test_where_the_notes_cannot_be_read_the_refusal_names_reads_that_let_the_next_edit_through`, `test_stop_on_change.py::test_a_run_of_several_edits_goes_through`, `test_stop_on_change.py::test_notes_that_are_not_the_ones_read_stop_the_model_too`

### ENGINE-HONEST-PARTIAL-RESULTS

- **Status:** engineering rule.
- **Decision:** `actions` lists what FL confirmed, in order, also when the code raised, was interrupted or lost its kernel. A call that failed adds nothing. An edit FL may or may not have made is reported as unconfirmed, never as done or as not done.
- **Why:** a failure halfway used to hide the changes already in the song.
- **Holds when:** a run of two edits whose second fails still reports the first.
- **Tests:** `test_actions.py::test_a_cell_reports_its_writes_and_keeps_them_past_a_mid_cell_error`, `test_actions.py::test_a_lost_kernel_still_reports_what_fl_already_has`, `test_actions.py::test_an_interrupted_cell_still_reports_what_fl_already_has`, `test_actions.py::test_a_refused_call_is_not_an_action`, `test_session_arrangement.py::test_a_partial_placement_identifies_earlier_bars_and_does_not_invite_replay`

### ENGINE-NO-REPLAY

- **Status:** engineering rule.
- **Decision:** the engine never sends an edit again after its answer is lost, late or contradictory, and that error is never marked retryable. A command that was certainly not carried out may be sent again: FL answered that it is busy, or nothing was sent.
- **Why:** a lost answer does not mean a lost edit. Sending it again can write the notes twice.
- **Holds when:** FL sees one command per edit, however the answer fails.
- **Tests:** `test_carrier_wire.py::test_bound_mutation_with_lost_reply_is_never_replayed`, `test_transport.py::test_an_unconfirmed_spooled_edit_cannot_be_retried_blindly`, `test_overwrite.py::test_an_overwrite_whose_answer_is_lost_is_not_sent_again`, `test_stop_on_change.py::test_no_error_offers_to_repeat_an_edit_whose_outcome_is_unknown`, `test_stop_on_change.py::test_a_call_fl_never_answered_is_not_retryable`, `test_controller_framing.py::test_a_request_the_engine_stopped_waiting_for_is_dropped`

### ENGINE-ONE-SONG-PER-RUN

- **Status:** engineering rule.
- **Decision:** a run edits the song that was open when it started, in the FL process it is connected to. A song opened during the run gets none of its edits. FL can load its controller script again while the song stays open, and often does so by itself seconds after its first start with a new or updated script. The run goes on then, but only when the Bridge it already knew to be in the song reports again after the new load answered. No edit is sent until FL has had the script loaded for a few seconds, so that second load is over by then; reads do not wait. A second FL is never edited, and when it is unclear which FL is meant the engine refuses. When the connected FL has closed, another one counts as that FL restarted only if it started after the last sign of the closed one. Otherwise it was open beside it, and every run is refused until the user has closed them all and opened one. A session started for one named song never follows the user to another.
- **Why:** edits have landed in a song opened while the model was working.
- **Holds when:** switching songs mid-run leaves the new song untouched, and the next run works on it. FL's first start with a new or updated script costs no edit. The script loaded again at any other time costs the run nothing but an edit whose answer was lost.
- **Tests:** `test_song_change.py::test_a_song_opened_during_a_run_gets_none_of_that_runs_edits`, `test_song_change.py::test_a_second_fl_beside_the_bound_one_is_never_edited`, `test_song_change.py::test_a_restarted_fl_is_followed`, `test_song_change.py::test_an_fl_started_while_the_bound_one_ran_is_refused_until_every_fl_is_closed`, `test_song_change.py::test_an_fl_open_beside_one_that_went_to_another_song_and_closed_is_refused`, `test_song_change.py::test_a_session_bound_to_a_saved_song_never_follows`, `test_song_change.py::test_the_next_run_edits_the_song_that_is_open_now`, `test_song_change.py::test_a_script_loaded_again_between_the_calls_of_a_run_costs_nothing`, `test_song_change.py::test_an_edit_waits_until_fl_is_past_loading_its_script_twice`, `test_song_change.py::test_only_an_edit_waits_and_only_just_after_fl_loaded_its_script`, `test_song_change.py::test_an_edit_that_fls_script_may_have_missed_is_not_sent_again`, `test_song_change.py::test_a_song_loaded_during_a_run_is_not_taken_for_the_script_loaded_again`, `test_song_change.py::test_a_change_by_hand_as_the_script_is_loaded_again_stops_the_run`, `test_controller_framing.py::test_bound_request_only_reaches_the_controller_that_answered`

### ENGINE-SAFE-OVERWRITE

- **Status:** engineering rule, derived from ENGINE-NO-UNDO: an overwrite that deletes unseen notes cannot be taken back.
- **Decision:** replacing or clearing notes, saving, and telling an app that a song is saved all need proof, in the same turn of FL, that the open song is the file the engine read and that the file holds everything. FL's changed flag must be the integer 0, FL must have saved since the engine first looked after `fl` last named a pattern, which that flag does not show and the engine remembers because a newly loaded script cannot, no change may have come from elsewhere, and the file's path, size and time must match. Otherwise nothing is sent. Adding notes deletes nothing and does not need this. A licensed FL saves first when that is certain to go to the right file. A trial cannot save, so there overwriting works only until the song's first change.
- **Why:** FL cannot list the notes in a pattern, so an overwrite can delete notes nobody has seen. A file name is not proof either: another folder can hold a song of the same name.
- **Holds when:** a note drawn a moment before a replace is still there after it.
- **Tests:** `test_overwrite.py::test_a_note_drawn_just_before_fl_overwrites_stays`, `test_overwrite.py::test_a_note_drawn_since_the_notes_were_read_stays`, `test_overwrite.py::test_only_a_flag_of_zero_says_the_file_holds_everything`, `test_overwrite.py::test_a_pattern_fl_renamed_is_not_in_the_file_until_the_next_save`, `test_overwrite.py::test_a_renamed_pattern_is_not_in_the_file_after_fl_loads_its_script_again`, `test_overwrite.py::test_after_a_change_the_trial_deletes_no_notes_and_still_adds`, `test_overwrite.py::test_only_the_exact_confirmation_says_a_song_is_saved`, `test_overwrite.py::test_the_notes_fl_read_are_replaced_then_cleared`, `test_session_notes.py::test_replacing_from_an_old_read_cannot_erase_a_later_addition`

### ENGINE-OPEN-FILE

- **Status:** engineering rule, derived from the safety goal of ENGINE-SAFE-OVERWRITE. The owner has not signed off on this method, and its limits are under "Not proven yet". Supersedes ENGINE-SAVE-ENDS-TRUST.
- **Decision:** only the file FL Studio itself has open says which file the open song is. The Bridge, inside FL, sees which file FL reads the song from and which one it writes the song to, and reports that file with its size and time. The controller script asks the Bridge of the open song for its number and the saves it has seen, so the report counts only when it is about the song open now. No two Bridges have the same number while FL runs. The report can still be the last song's for a few seconds after FL opens another; until it is the open song's, nothing is read, saved or overwritten on its word. What `fl` wrote in one song is never taken for another's. Nothing else is proof: not the song's name, a file's time, a count of saves, a finished save, or a file the user chose in an app.
  - **In an app that chose a file:** while FL has another file open, or nothing shows which one, a save, an overwrite and the app's restore are refused, and no file changes.
  - **With no such app:** `fl` follows the song to the file FL saves it to.
  - **Reading** needs the same proof. The notes, the playlist and the song's samples come only from the file FL was seen to have open, with the size and time it was seen with. Otherwise the read is refused and says so. No file is looked for by the song's name. Tempo, channels and mixer are read from FL itself and need no file.
  - **To recover:** the user opens the chosen song in FL, or saves the open song once. A song that had the Bridge when FL opened it needs no save.
- **Why:** after a Save As under the same name in another folder, FL reports the same song name and no unsaved change. Earlier versions of this rule each took something else as proof and were wrong: the name; the engine's own last save, when a Save As followed at once; a supposed automatic backup; a newer time on the first file, which another program can give it; a file chosen in the app while FL had another one open; and the Bridge's number while it could repeat, which it did because FL unloads the Bridge with its song.
- **Holds when:** after such a Save As, while FL goes from one song to another of the same name and back, and with the wrong file chosen, a replace, a clear, a save and an app's restore are all refused and both files are untouched, and no read returns the other file's notes. An ordinary save by the user, or opening the chosen file, allows them.
- **Tests:** `test_overwrite.py::test_a_song_saved_into_another_folder_is_not_overwritten`, `test_overwrite.py::test_a_later_time_on_the_first_file_never_makes_it_the_open_one`, `test_overwrite.py::test_a_song_saved_by_hand_where_it_was_is_still_overwritten`, `test_overwrite.py::test_a_save_as_in_the_turn_before_the_edit_stops_it`, `test_overwrite.py::test_a_save_as_right_after_fls_own_save_is_not_hidden_by_it`, `test_overwrite.py::test_an_autosave_never_hides_a_save_as`, `test_overwrite.py::test_an_autosave_does_not_end_trust_in_the_open_file`, `test_overwrite.py::test_without_the_open_songs_file_from_the_bridge_nothing_is_overwritten`, `test_overwrite.py::test_only_an_exact_answer_says_which_saves_the_bridge_saw`, `test_overwrite.py::test_a_song_that_gets_the_bridge_later_is_known_from_its_next_save`, `test_overwrite.py::test_with_no_app_to_keep_copies_fl_follows_the_song_to_its_new_file`, `test_overwrite.py::test_a_file_fl_was_not_seen_to_open_is_never_read_for_the_open_song`, `test_overwrite.py::test_a_file_changed_by_another_program_is_not_read_for_the_open_song`, `test_overwrite.py::test_a_song_of_the_same_name_is_never_taken_for_the_last_one_while_fl_opens_it`, `test_overwrite.py::test_a_late_report_of_the_last_song_is_not_a_save_of_the_open_one`, `test_song_file.py::test_a_file_with_another_name_than_the_songs_is_not_its`, `test_song_file.py::test_the_hosts_file_counts_once_fl_is_seen_to_open_it`, `test_song_file.py::test_only_a_whole_report_names_the_file_fl_has_open`, and in the Bridge's own tests `bridge_song_file_test.cpp` and `shipped_bridge_check.cpp`

### ENGINE-SAVES

- **Status:** owner, 2026-12-28: a licensed FL keeps saving after a note write to check it, and this is disclosed, including that the save can hold what the user changes at the same time. Connecting and reading never save. Also owner, 2026-12-28, for a desktop app: one automatic save, before the first edit. The delays and the wording are an engineering rule.
- **Decision:** the engine has FL save the song only for:
  - `fl.save()`, or an app's own request for it;
  - a replace or clear, before it, when the song has changes its file lacks;
  - a note write on a licensed FL, after it, to read the notes back.
  Each save holds everything the user has changed by then, and `Track.write` says so. Connecting, Doctor and every read ask for none. A read that needs unsaved changes raises and names `fl.save()`. A trial FL is never asked to save.
- **When the check is not possible:** FL's acknowledgement stands and the write is not sent again. When the song's file is in doubt, an app's song is not saved for the check either.
- **Why:** a desktop app reads the song when it connects, so a read that saved put the user's unsaved work into their file before they had asked for anything. Without the save after a write, a note FL stored differently would go unnoticed.
- **Holds when:** no read reaches FL's save command, whatever has changed.
- **Tests:** `test_overwrite.py::test_reading_a_song_never_saves_it`, `test_session_bridge.py::test_a_read_never_saves_what_the_user_drew`, `test_overwrite.py::test_a_licensed_fl_saves_a_write_to_check_it_with_what_the_user_changed_meanwhile`, `test_overwrite.py::test_a_write_that_no_save_can_check_stands_and_is_not_sent_again`, `test_overwrite.py::test_an_apps_song_is_never_saved_while_its_file_is_in_doubt`, `test_overwrite.py::test_the_users_unsaved_change_is_saved_before_its_roll_is_replaced`

### ENGINE-MATCHED-PARTS

- **Status:** engineering rule.
- **Decision:** the engine, the controller script and the Bridge ship as one matching set. The engine edits only when the running script is the exact one it shipped and the Bridge states the same protocol number (7 in 0.1.53). A mismatch refuses and names the part to update. There is no compatibility path for an older part. A refusal lasts only while the part is wrong: FL is asked again before each edit or read, never judged by an earlier answer.
- **Why:** parts of different versions disagreed about what a reply meant.
- **Holds when:** an older script or Bridge receives no edit, and the app that was refused works as soon as FL has loaded the right one.
- **Tests:** `test_session_bridge.py::test_unspoken_heartbeat_proto_refuses_a_note_write`, `test_session_link.py::test_a_stale_controller_is_sent_nothing_until_a_matching_one_says_hello`, `test_session_link.py::test_fl_is_asked_again_after_its_script_was_refused`, `test_contract.py::test_desktop_install_contract_matches_the_exact_shipped_controller`

### ENGINE-EVERY-FL

- **Status:** owner, 2026-12-27: setup adapts to the FL versions it finds, unfamiliar ones included. How it isolates a copy that cannot be set up is an engineering rule.
- **Decision:** setup looks at every FL Studio it finds, including versions nobody has listed, and sets each one up from what it reads there. One that cannot be set up is named with its reason and does not block the others. Nothing is written to one that was skipped. There is no list of approved versions, and an unknown version is not claimed to be tested.
- **Why:** setup used to fail as a whole because of one unusable copy.
- **Holds when:** a usable FL next to a broken one is set up, and the broken one is unchanged.
- **Tests:** `test_install_hosts.py::test_bad_app_does_not_redirect_setup_or_block_a_sibling`, `test_install_hosts.py::test_plain_setup_only_changes_initialized_hosts`, `test_install_hosts.py::test_listing_isolates_rejections_and_does_not_follow_links`, `test_install_hosts.py::test_bridge_and_controller_recover_together`

### ENGINE-OTHER-APPS-SETTINGS

- **Status:** owner, 2026-12-27, for a desktop app's setup only: update automatically and warn. The report's form is an engineering rule.
- **Decision:** when a desktop app updates the engine, setup reports which other AI apps are set to use an older one. It is a warning, never a failed setup, and those settings are not changed. This covers setup run by a desktop app, which passes `--no-clients`. `fl-mcp-install` run by a person is different: see "Proposed, not decided".
- **Why:** an app held to an older engine stops being able to edit, and nothing said why.
- **Holds when:** the plan lists every app it found and their files are byte for byte the same.
- **Tests:** `test_client_pins.py::test_every_app_and_every_registration_is_listed_and_nothing_is_changed`, `test_client_pins.py::test_settings_that_cannot_be_read_are_unknown_and_never_fail_the_plan`, `test_client_pins.py::test_the_plan_carries_no_settings_text`, `test_install_clients.py::test_no_clients_flag_skips_client_step`

### ENGINE-OPEN-BOUNDARY

- **Status:** owner, 2026-09-05: the Bridge, engine, controller script and knowledge documents are open under MIT ([37](37-oss-launch-decision.md)). What is supported for others to build on is an engineering rule.
- **Decision:** the engine, controller script, Bridge source and these documents are public under MIT. Supported for others to build on: the `run` tool and its results, the `fl` methods in [the SDK reference](sdk-reference.md), [the contract file](../contracts/fl-mcp.json) and the installed commands. Everything else, such as the messages between engine, script and Bridge, can change in any release. FL Studio's SDK is never included.
- **Why:** people need to know what they can rely on.
- **Holds when:** the contract file and the reference are generated from the code and match it.
- **Tests:** `test_contract.py::test_checked_in_contract_is_current`, `test_manual.py::test_checked_in_reference_is_generated_from_the_docstrings`

## Superseded

| ID | What it said | Replaced by |
| --- | --- | --- |
| ENGINE-MODEL-UNDO | `fl.undo()` and `fl.draft()` took back the engine's own changes through FL's Undo, up to 0.1.52. Counting steps, marks in the song and watching the keyboard were each tried to tell whose step was newest. None could prove it. | ENGINE-NO-UNDO |
| ENGINE-NAMED-UNDO-STEPS | Each of the model's actions would be one named undo step ([11](11-interface-spec.md)). FL gives no way to read a step's name back. | ENGINE-NO-UNDO |
| ENGINE-SEPARATE-TOOLS | `get_scene`, `check`, `render` and workspace tools beside `run`. | ENGINE-ONE-TOOL |
| ENGINE-FILE-WRITES | When the Bridge could not take notes, they were written into the song file and FL was reopened. | ENGINE-SAFE-OVERWRITE |
| ENGINE-NAME-IS-IDENTITY | The open song was the one file with FL's reported name. | ENGINE-OPEN-FILE |
| ENGINE-SAVE-ENDS-TRUST | A count of FL's saves ended what was known of the open file, and the next save the engine saw reach the known file restored it, by the file's newer time. Never released. | ENGINE-OPEN-FILE |

## Proposed, not decided

- Whether `fl-mcp-install` run by a person should keep an app's version pin. Today it does not: in every AI app it finds, it writes its own `command` and `args` into the `fl-studio` entry, so `fl-studio-agent==0.1.52` becomes `fl-studio-agent`. It keeps the entry's other keys and the other servers, and saves a `.bak` first. `--no-clients` leaves every app's settings alone. `test_install_clients.py::test_setup_replaces_a_version_pin_and_keeps_the_rest` shows the present behaviour. It does not make it a decision.
- Whether `fl.undo` and `fl.draft` should be removed from the SDK. They stay so that code that calls them gets the reason.

## Not proven yet

- ENGINE-OPEN-FILE rests on FL having the song's file open while the Bridge loads. That was measured on Windows, on FL 26.1.6 and 26.2.3 (trial), and on a Mac, on FL 26.1.5 (licensed), where the Bridge named the right file in all three loads of one run. Where FL closes the file sooner, an app's song needs one save by the user after it is opened, and so does reading any song's notes: a refusal, never a write to the wrong song or a read of it. Those runs used test builds. A Bridge built from the native code of 0.1.53 has since named the right file on Windows, on both trials, with two songs of one name opened in turn. On a Mac it has not been run in FL yet.
- Another program that changes the open song's file in the moment between FL finishing a save and the Bridge reading its time (within about 60 ms) is not seen.
- A copy of the song that FL writes under the same name in another folder without making it the open song would be taken for the open file until FL's next save. No FL command is known to do this.
- A song without the Bridge that was open before the engine needs one save by the user before its notes can be read or an app can save or restore it. On a trial, which cannot save its notes, it has to be opened again with the Bridge in it.
- FL's changed flag has not been measured for every kind of edit. A kind of edit that leaves it at 0 would defeat ENGINE-SAFE-OVERWRITE. Known to set it: notes, steps, channel volume and name, mixer faders, effect parameters set by script, an Undo past a save and, on the 26.2.3 trial, an added instrument channel and recorded automation. Known not to set it: a pattern named by a script, on both trials. `fl` accounts for its own, but once FL loads its script again only the engine that named the pattern still knows. A pattern the user names in FL does set it, on both trials.
- An FL is known to have been open by its Bridge's last report. For a song without the Bridge it is only the last run that shows it, so a second FL opened after that run and before the first one closed would be taken for the first one restarted.
- ENGINE-EVERY-FL has been tested with made-up installations of unknown versions, not with an FL released after 0.1.53.

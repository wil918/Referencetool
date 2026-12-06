"""SQLite storage for reference metadata (title, tags, notes, etc.)."""
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS reference_items (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    filepath TEXT NOT NULL,
    title TEXT,
    source TEXT,
    tags TEXT,
    description TEXT,
    notes TEXT,
    content_hash TEXT,
    is_own_work INTEGER NOT NULL DEFAULT 0,
    date_added TEXT NOT NULL
);
"""

PROJECTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    date_created TEXT NOT NULL
);
"""

PROJECT_REFERENCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_references (
    project_id TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    date_added TEXT NOT NULL,
    PRIMARY KEY (project_id, reference_id)
);
"""

ANALYSES_SCHEMA = """
CREATE TABLE IF NOT EXISTS analyses (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    reference_ids TEXT NOT NULL,
    transcript TEXT NOT NULL,
    date_created TEXT NOT NULL
);
"""

SIMILARITY_SCORES_SCHEMA = """
CREATE TABLE IF NOT EXISTS similarity_scores (
    reference_id_a TEXT NOT NULL,
    reference_id_b TEXT NOT NULL,
    score REAL NOT NULL,
    computed_at TEXT NOT NULL,
    PRIMARY KEY (reference_id_a, reference_id_b)
);
"""

# Web captures from the browser extension.
#
# This table does three jobs at once, which is why it isn't just extra columns
# on reference_items:
#
#   1. Provenance. A reference_item has a single free-text `source`; a capture
#      has a whole chain (page URL, canonical URL, the direct image URL, and
#      sometimes an original source the page itself credits). `envelope` holds
#      the full capture JSON including per-field metadata provenance, so the
#      raw evidence survives even if a value is later normalised.
#   2. A durable work queue. Tagging + embedding takes seconds, far too long to
#      hold a browser popup open, so captures are queued and processed by a
#      background worker. Rows left mid-flight are re-queued on next boot.
#   3. A dedupe index. Content hashing can only happen once bytes are in hand;
#      matching on URL first lets the extension warn before anything downloads.
#
# reference_id is set once ingestion succeeds -- or, for a duplicate, to the
# existing reference that already held those bytes.
CAPTURES_SCHEMA = """
CREATE TABLE IF NOT EXISTS captures (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    reference_id TEXT,
    error TEXT,
    kind TEXT NOT NULL,
    source_url TEXT,
    canonical_url TEXT,
    image_url TEXT,
    domain TEXT,
    envelope TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Colour analysis, one row per reference.
#
# Separate from reference_items rather than extra columns on it, for the same
# reason `captures` is: it's a derived artefact with its own lifecycle. It can
# be recomputed from the image at any time, it's versioned independently of
# the reference, and a whole-archive backfill rewrites it wholesale without
# touching library data.
#
# `version` and `content_hash` together are the cache key. version identifies
# the algorithm (see colour.ANALYSIS_VERSION); content_hash is the reference's
# own file hash, so an image replaced on disk invalidates its analysis rather
# than silently keeping a profile of the old picture.
COLOUR_ANALYSIS_SCHEMA = """
CREATE TABLE IF NOT EXISTS colour_analysis (
    reference_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    content_hash TEXT,
    profile TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
"""

# --- Project spaces ---------------------------------------------------------
#
# The workspace side of a project: how its references are filed (folders), what
# its homepage shows (widgets), its own settings, and the free-form canvas.
# Every one of these tables hangs off a project id and dies with the project --
# see delete_project().

# Folders file a project's references into named groups.
#
# A folder belongs to exactly one project; project_id is never null. There is
# deliberately no global folders table: the Archive's cross-project folder view
# is a roll-up by folder NAME, computed as a query at read time. That is what
# makes a "Texture" folder in three different projects aggregate in the Archive
# without any of them sharing a row. Storing global folders instead would force
# an answer to "which project owns this name", and the answer is that none of
# them do.
#
# is_default records origin -- one of the six folders every new project starts
# with -- not protection. Default folders rename and delete like any other.
FOLDERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS folders (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    name TEXT NOT NULL,
    position INTEGER NOT NULL,
    is_default INTEGER NOT NULL DEFAULT 0,
    date_created TEXT NOT NULL
);
"""

# Which references are filed in which folder.
#
# Many-to-many on purpose: one reference may sit in several folders at once,
# because a folder is a view over the project rather than an owner of its
# contents. Deleting a row here only unfiles the reference -- its project
# membership and its archive record are untouched. For the same reason folders
# never filter the project grid page, which always shows the whole project.
FOLDER_REFERENCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS folder_references (
    folder_id TEXT NOT NULL,
    reference_id TEXT NOT NULL,
    date_added TEXT NOT NULL,
    PRIMARY KEY (folder_id, reference_id)
);
"""

# Widgets on a project's homepage grid.
#
# parent_id is the container link: NULL means the widget sits on the grid
# itself, non-null means it sits inside that container widget. x/y/w/h are grid
# cells, measured within whichever of the two the widget lives in.
#
# Nesting is one level deep -- containers hold leaf widgets, never other
# containers -- but that rule lives in app.py rather than here, because it
# depends on which types count as containers, and that is an application
# concept the schema has no opinion about.
WIDGETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS widgets (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    type TEXT NOT NULL,
    parent_id TEXT,
    x INTEGER,
    y INTEGER,
    w INTEGER,
    h INTEGER,
    locked INTEGER NOT NULL DEFAULT 0,
    config TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    date_created TEXT NOT NULL
);
"""

# One JSON blob of settings per project.
#
# A blob rather than columns because these are frontend preferences that come
# and go as the project page changes; adding a toggle shouldn't need a schema
# migration, and nothing ever queries across projects by a setting's value.
PROJECT_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_settings (
    project_id TEXT PRIMARY KEY,
    settings TEXT NOT NULL
);
"""

# Saved appearance presets, global rather than per project -- the point is
# reusing one look across projects, so there is no project_id here at all.
# `settings` is the exact same JSON shape project_settings stores; saving a
# style is a copy of the project's current settings blob, and applying one is
# a copy back. A project that applies a style then stores the copy as its own
# project_settings row -- deleting the style later must not change that
# project (see delete_style), so there is deliberately no foreign key from
# either table to the other.
STYLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS styles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    settings TEXT NOT NULL,
    date_created TEXT NOT NULL
);
"""

# Saved colour palettes, global rather than per project -- same shape of idea
# as styles above: a name given to a snapshot that would otherwise vanish the
# moment the page that generated it is left. `profile` is a whole colour.py
# profile dict (palette entries with their Lab, rgb AND weight, plus the hue/
# lightness/saturation histograms), not just the swatch list -- style_gen.py
# needs the weights to map proportion to area, and a profile is cheap enough
# to store whole that there is no reason to keep only part of it. `source` is
# either "archive" (generated across every reference) or a folder id, exactly
# as it was chosen from when the palette was saved -- purely descriptive, it
# is never joined against or validated, so a deleted folder leaves a palette
# with a source that no longer resolves to anything, which is fine.
PALETTES_SCHEMA = """
CREATE TABLE IF NOT EXISTS palettes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    profile TEXT NOT NULL,
    source TEXT,
    date_created TEXT NOT NULL
);
"""

# Saved widget arrangements, global rather than per project -- same shape of
# idea as styles above, but for layout instead of appearance. `widgets` is a
# JSON list of portable widget entries (see capture_layout_widgets): type,
# geometry, config and parent nesting, with nesting expressed as an index into
# this same list rather than a widget or project id, so a layout carries no
# reference back to the project it was captured from -- deleting that project
# leaves every layout saved from it fully usable.
LAYOUTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS layouts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    widgets TEXT NOT NULL,
    date_created TEXT NOT NULL
);
"""

# Nodes on a project's infinite canvas.
#
# One table for all five kinds (reference | text | widget | shape | pages)
# rather than five, because the canvas drags, locks, z-orders and connects all
# of them identically. Only what gets drawn inside the box differs:
# reference_id points at the archive for a reference node, content holds the
# body of a text node, config holds a widget node's settings or (kind =
# "shape") the shape's own { shape: "rect" | "ellipse", fill, stroke,
# strokeWidth }.
#
# kind = "pages" is a portfolio spread: one node that owns its pages, so
# moving or resizing it carries every page with it. Its config holds the
# layout and the page order -- { layout, orientation, cover, gap, pages: [
# { page_id, fit, crop? } ] } -- and a page is never a node of its own.
# reference_id stays NULL on the node itself; page_id points into
# portfolio_pages (below), one per page, and null there is an empty slot. See
# spreads.py. Spreads used to name archive references instead; portfolio.py's
# migrate_spread_references rewrites any that still do.
#
# x/y/w/h are REAL world coordinates, never screen coordinates -- a screen
# position stops meaning anything the moment the canvas is panned or zoomed.
CANVAS_NODES_SCHEMA = """
CREATE TABLE IF NOT EXISTS canvas_nodes (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    reference_id TEXT,
    x REAL,
    y REAL,
    w REAL,
    h REAL,
    locked INTEGER NOT NULL DEFAULT 0,
    content TEXT,
    config TEXT,
    z_index INTEGER NOT NULL DEFAULT 0
);
"""

# Connections drawn between canvas nodes. `style` is a JSON blob for the same
# reason widgets.config is: how a line looks is a frontend decision.
CANVAS_EDGES_SCHEMA = """
CREATE TABLE IF NOT EXISTS canvas_edges (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    source_node_id TEXT NOT NULL,
    target_node_id TEXT NOT NULL,
    style TEXT
);
"""

# Pages staged for a project's portfolio spreads.
#
# A page is a working file, not an archive record: it is not tagged, not
# embedded, not searchable, and costs nothing to upload, replace or delete. That
# is the point of the table -- every revision of a page used to go through the
# capture queue and leave another near-duplicate reference behind. A page only
# reaches the archive by being promoted (portfolio.promote), which is explicit.
#
# Project-scoped, not spread-scoped: a page can exist before it has a slot, and
# a replaced page stays here as its own row, which is how versions accumulate
# somewhere cheap. A spread's page entry points at one of these by id.
#
# width/height are the image as DISPLAYED (spreads.image_size applies EXIF
# orientation), because that is the shape that prints. filepath is relative to
# config.PORTFOLIO_DIR. content_hash is the sha256 of the file's bytes, the
# same as reference_items.content_hash -- it keys the thumbnail cache
# (thumbnails.py) and is how a page is recognised as already promoted, so no
# "promoted" column exists to drift out of step with the archive.
#
# filename is the name the file arrived with: shown in the management view and
# the title a promoted page starts with (the stored file is named by id).
# ever_placed is set by db.py itself whenever any spread's config names the
# page, and never cleared. It is what tells an upload that is still waiting for
# a slot from a page that was on the document and came off it -- an earlier
# version -- which a bulk "fill empty pages" must not put back.
PORTFOLIO_PAGES_SCHEMA = """
CREATE TABLE IF NOT EXISTS portfolio_pages (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    filepath TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    uploaded_at TEXT NOT NULL,
    filename TEXT,
    ever_placed INTEGER NOT NULL DEFAULT 0
);
"""

PROJECT_SPACE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_folders_project ON folders(project_id)",
    # The reverse lookup: which folders a given reference is filed in, and the
    # cleanup path when it's deleted from the archive.
    "CREATE INDEX IF NOT EXISTS idx_folder_references_reference ON folder_references(reference_id)",
    "CREATE INDEX IF NOT EXISTS idx_widgets_project ON widgets(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_canvas_nodes_project ON canvas_nodes(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_canvas_edges_project ON canvas_edges(project_id)",
    # Upload looks a page up by (project, hash) to recognise one it already has.
    "CREATE INDEX IF NOT EXISTS idx_portfolio_pages_project ON portfolio_pages(project_id, content_hash)",
)

# What a brand new project starts with. The folder names are the six lenses
# the tool thinks in. The widgets are a hand-frozen snapshot of what a project
# called "Default Project Layout" looked like when this was captured -- baked
# in as plain data rather than looked up at creation time, so deleting that
# project (or never having made one) can never change what a new project
# starts with; it was only ever a convenient place to arrange the default by
# eye. Positions are grid cells in the 24-column homepage grid.
#
# Each entry is the same portable shape a saved layout's `widgets` column
# holds (see capture_layout_widgets): type, geometry, config and a `parent`
# that is an index into this same tuple (never a widget id) for nesting --
# None here throughout, since this default has no container widgets.
DEFAULT_FOLDER_NAMES = ("Texture", "Colour", "Form", "Vibe", "Fashion", "Narrative")
DEFAULT_WIDGETS = (
    {"type": "title", "x": 9, "y": 0, "w": 6, "h": 2, "locked": False, "config": None, "parent": None},
    {"type": "settings", "x": 21, "y": 0, "w": 1, "h": 1, "locked": False, "config": None, "parent": None},
    {"type": "exit", "x": 22, "y": 0, "w": 2, "h": 1, "locked": False, "config": None, "parent": None},
    {"type": "grid-button", "x": 21, "y": 1, "w": 3, "h": 1, "locked": False, "config": None, "parent": None},
    {"type": "colourspace", "x": 0, "y": 2, "w": 9, "h": 12, "locked": False, "config": None, "parent": None},
    {"type": "notepad", "x": 9, "y": 2, "w": 6, "h": 12, "locked": False, "config": {"content": ""}, "parent": None},
    {"type": "canvas", "x": 15, "y": 2, "w": 9, "h": 12, "locked": False, "config": None, "parent": None},
)

COLOUR_ANALYSIS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_colour_version ON colour_analysis(version)",
)

CAPTURES_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_captures_image_url ON captures(image_url)",
    "CREATE INDEX IF NOT EXISTS idx_captures_canonical_url ON captures(canonical_url)",
    "CREATE INDEX IF NOT EXISTS idx_captures_source_url ON captures(source_url)",
    "CREATE INDEX IF NOT EXISTS idx_captures_status ON captures(status)",
)

# A capture is only ever in one of these states.
CAPTURE_QUEUED = "queued"
CAPTURE_PROCESSING = "processing"
CAPTURE_DONE = "done"
CAPTURE_DUPLICATE = "duplicate"
CAPTURE_FAILED = "failed"
# Statuses that still need work doing on them -- used both to re-queue after a
# restart and to decide whether a capture counts as "already saved".
CAPTURE_PENDING_STATUSES = (CAPTURE_QUEUED, CAPTURE_PROCESSING)


# --- Schedule -----------------------------------------------------------
#
# The scheduling side of a project: deliverables it owes, the tasks that get
# there, where those tasks can happen, what else already occupies the
# calendar, and the scheduler's own output. Unlike folders/widgets/canvas
# above, most of this does NOT die with its project -- see the per-table notes
# below for exactly what does and doesn't.

# What a project owes, and when. `spec` is JSON rather than columns because
# brief formats (the source a deliverable's requirements were extracted from)
# change from year to year and course to course; forcing that into columns
# would mean a migration every time a new brief shape shows up.
# brief_id / source_key are provenance: which imported brief created this row,
# and a stable identifier for the thing in that brief it came from. Both NULL
# means hand-made -- the common case, and it must keep behaving exactly as a
# hand-made row always has. source_key is derived from the brief's own words
# (the part number / printed heading), never from the model-written title,
# which can be rephrased between runs; that stability is what lets a re-import
# of a revised brief recognise this as the same deliverable rather than a new
# one. See briefs.assign_source_keys.
DELIVERABLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliverables (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    due_at TEXT,
    weighting REAL,
    spec TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    brief_id TEXT,
    source_key TEXT
);
"""

# A unit of work. project_id is nullable ON PURPOSE: a task with no project is
# a normal, first-class thing (errands, admin, anything not tied to
# coursework) and it competes for the same calendar hours as project work --
# it must never be forced to have a project.
#
# est_minutes/importance/difficulty each have a matching *_source column
# ('user' or 'generated'). A duration the user typed and one Claude guessed
# have to stay distinguishable, or a later estimator that trains on past
# actuals would end up training on its own earlier guesses.
#
# support_level here is needs | prefers | independent -- a *requirement* about
# how much this task needs another person around. That is a different
# vocabulary from commitments.support_level (priority | ambient | none) on
# purpose: a commitment describes a window of time, a task describes a need,
# and conflating them would make one of the two vocabularies lie.
#
# recurrence_id links a task back to the recurrence_rules row that spawned it.
# continues_task_id chains a remainder task back to the partially-done task it
# picks up from, when a task can't be finished in one sitting. slip_count
# counts how many times this task has been bumped to a later block by a
# replan, for the scheduler to weigh against always deferring the same task.
#
# is_domestic marks chores (laundry, a food shop) -- ordinary tasks in every
# other respect, but placed differently: domestic hours by default, working
# hours only when the schedule already has you at home or there's no
# away-from-home work left that day (see scheduling._domestic_tiers). A flag
# rather than a separate table because nothing else about a domestic task
# differs -- estimate, actuals and dependencies all apply the same way.
#
# brief_id / source_key are provenance, same meaning as on deliverables: the
# imported brief that created this task and a stable key for the brief item it
# came from. Both NULL for a hand-made task. A brief-created task that has since
# been worked (done, partial, or carrying a task_actuals row) is no longer a
# mere import artefact and a brief reset keeps it -- see reset_brief.
#
# sequence_position is the SOFT ordering a brief's task skeleton carries: its
# 1-based position among the tasks a deliverable extraction returned, i.e. the
# order they actually happen in (research, then develop, then select, then
# mount). NULL for a hand-made task or one with no known place in a sequence.
# This is deliberately not a hard constraint -- see task_dependencies for
# that -- it only biases scheduling._earliest_start_bias so a late-sequence
# task isn't placed in the project's first week merely because nothing
# formally blocks it.
TASKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    deliverable_id TEXT,
    title TEXT NOT NULL,
    description TEXT,
    measurable_goal TEXT,
    deadline TEXT,
    required_location_id TEXT,
    support_level TEXT NOT NULL DEFAULT 'independent',
    est_minutes INTEGER,
    importance INTEGER,
    difficulty INTEGER,
    is_finishing INTEGER NOT NULL DEFAULT 0,
    is_domestic INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    recurrence_id TEXT,
    continues_task_id TEXT,
    slip_count INTEGER NOT NULL DEFAULT 0,
    est_minutes_source TEXT,
    importance_source TEXT,
    difficulty_source TEXT,
    created_at TEXT NOT NULL,
    brief_id TEXT,
    source_key TEXT,
    sequence_position INTEGER
);
"""

# A task may not be scheduled before every task it depends on is done. A plain
# edge table rather than an ordered list column because the cycle check (see
# task_dependency_cycle) and any future topological sort both want to walk
# this as a graph, not parse a string.
TASK_DEPENDENCIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id TEXT NOT NULL,
    depends_on_task_id TEXT NOT NULL,
    PRIMARY KEY (task_id, depends_on_task_id)
);
"""

# How a task actually went, recorded once it's done. A separate table rather
# than columns on tasks for the same reason colour_analysis isn't columns on
# reference_items: it's derived, one-shot data with its own lifecycle (it
# doesn't exist until the task is finished), not a property of the task
# itself.
TASK_ACTUALS_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_actuals (
    task_id TEXT PRIMARY KEY,
    actual_minutes INTEGER,
    actual_difficulty INTEGER,
    actual_importance INTEGER,
    completed_at TEXT NOT NULL,
    notes TEXT
);
"""

# The scheduler's OUTPUT, not an editable plan. Every replan regenerates this
# table's contents wholesale for the tasks it touches -- it must never mutate
# a task row to reflect where that task landed. kind distinguishes a block
# that IS the task ('task') from a block the scheduler inserted around it:
# 'travel' for a trip (to a task's location, or as part of a commitment's
# home-first chain -- see below), 'prep' for a home-first getting-ready block,
# and 'break' for a rest the scheduler wedged into a long run of work. Only
# 'task' blocks are work the estimator should ever learn from.
#
# task_id and commitment_id are each nullable, and a row sets at most one
# (enforced by the CHECK below, not just by convention): a 'task' or
# task-travel block belongs to the task, a home-first 'prep' or 'travel'
# block belongs to the commitment whose chain it's part of, and a 'break'
# belongs to neither -- it's just reserved time between task blocks.
#
# start and end come in two shapes, because the scheduler's precision decays
# with distance (see SLOT_DETAIL_DAYS in scheduling.py). A near-term block
# carries a full "YYYY-MM-DDTHH:MM:SS" -- a real time of day. A block further
# out carries a bare "YYYY-MM-DD" in both columns: that task, that day, no
# claim about when, because a time five weeks out would be fiction. Its
# length lives on the task's est_minutes rather than in the row, and
# scheduling.block_granularity is what tells the two apart. Both sort
# correctly in a range query, since "2026-03-15" precedes "2026-03-15T09:00".
# Breaks and home-first chain blocks are only ever emitted at slot precision
# (see scheduling._blocks) -- a day-granularity allocation has no timeline for
# either to attach to.
SCHEDULED_BLOCKS_SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_blocks (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    commitment_id TEXT,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    is_locked INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'task',
    generated_at TEXT NOT NULL,
    CHECK (task_id IS NULL OR commitment_id IS NULL)
);
"""

# Anything already on the calendar that isn't a task the scheduler placed
# itself -- classes, shifts, appointments, imported calendar events, and
# personal events added by hand. Its own support_level vocabulary
# (priority | ambient | none) describes how much this WINDOW demands
# attention, which is a different question from a task's support_level (see
# TASKS_SCHEMA). source/external_uid identify where an imported commitment
# came from, so a re-import can update rather than duplicate it -- both are
# NULL for a commitment added by hand through the plain personal-event form.
#
# home_first and prep_minutes describe a chain of immovable prep/travel
# blocks the scheduler inserts working backwards from this commitment's own
# start (see scheduling.home_first_chain) -- prep_minutes is only meaningful
# when home_first is set. Neither goes through Claude: personal events are a
# plain form, not the task-estimation flow in task_ai.py.
#
# location_id ties a commitment to a real locations row -- it's what support
# windows match a task's required_location_id against (see TASKS_SCHEMA),
# and it's how an imported timetabled session gets its opening hours. A
# personal event's own venue is different: location_name is free text (a
# haircut doesn't need to be a place already in the archive), and
# travel_minutes is the trip FROM HOME the home-first chain actually costs --
# entered directly, or pre-filled from a matching location's
# travel_minutes_from_home and then left editable, but never required to
# come from the locations table. location_id is still set when the typed
# name matches a saved location (so the two stay linked for that
# convenience), but scheduling.home_first_chain reads location_name/
# travel_minutes, not location_id, for the venue leg.
#
# meta is JSON: the structured fields ics_import.py's parser can confidently
# pull out of an institutional feed's house format (module_code, module_name,
# delivery_type, site, room, details, lecturer), plus a "group" list and a
# "mine" flag (which of an institution's parallel teaching groups a session is
# for, and whether that includes the user -- see schedule_settings.cohort_group),
# a "field_sources" map naming any field the deterministic parser did NOT
# produce ("group" for a room resolved from the group order, "model" for a gap
# filled by commitment_classify.py), and a "raw" object holding the feed's own
# summary/location/description text so a later reparse -- the parser improving,
# or the university changing its export -- never needs a re-fetch. Its own JSON
# column rather than a dozen of its own, and versioned by convention rather than
# a schema field, for the same reason as deliverables.spec: parsed source data
# whose shape is expected to move. Always NULL for a commitment entered by hand
# -- there's no feed to parse.
#
# capacity_override is the user's manual answer to "does this session count
# against my schedule". A sync classifies a session as not-mine (a different
# group's parallel session) or exempt (an Optional Event) and it then blocks no
# time; this column, which a sync NEVER writes, lets the user force it back in
# (1) or out (0) regardless -- see _commitment_to_dict's counts_for_capacity.
# NULL means "trust the classification", and is the case for everything the
# user hasn't touched.
COMMITMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS commitments (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    start TEXT NOT NULL,
    end TEXT NOT NULL,
    kind TEXT,
    location_id TEXT,
    support_level TEXT NOT NULL DEFAULT 'none',
    source TEXT,
    external_uid TEXT,
    energy_cost INTEGER,
    home_first INTEGER NOT NULL DEFAULT 0,
    prep_minutes INTEGER,
    location_name TEXT,
    travel_minutes INTEGER,
    meta TEXT,
    capacity_override INTEGER
);
"""

# The last ICS feed URL the user configured, remembered so re-syncing it
# doesn't mean pasting it again -- see ics_import.py. Wholesale single-row
# storage, same delete-then-insert contract as working_hours; there's only
# ever one, so no id column to key it on.
ICS_FEED_SCHEMA = """
CREATE TABLE IF NOT EXISTS ics_feed (
    feed_url TEXT NOT NULL
);
"""

# A cache of the model's classification of one distinct feed-description SHAPE
# -- the fallback commitment_classify.py runs for the events the deterministic
# parser couldn't fully classify (see ics_import.py). Its own table, keyed and
# versioned exactly like colour_analysis: `description_hash` is a hash of the
# raw DESCRIPTION with its volatile parts (event id, week numbers, dates)
# normalised away, so many events collapse to one row; `version` is the
# algorithm version (commitment_classify.CLASSIFY_VERSION), so a re-sync after
# the prompt changes recomputes, and a re-sync that changes nothing re-pays for
# nothing. `fields` is the JSON the model returned for that shape
# (module_code / module_name / delivery_type / site / room / details, any of
# them null). Recomputable and disposable -- a wipe just means the next sync
# with an API key refills it.
COMMITMENT_CLASSIFICATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS commitment_classification (
    description_hash TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    fields TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
"""

# A place work can happen. travel_minutes_from_home is a cheap default the
# scheduler can use before location_travel has a specific pair on file.
#
# parent_location_id separates DISPLAY from TRAVEL: a specific place (Studio
# 3, the Library, E1.01) points at an umbrella (Harrow Campus) that is what
# travel is actually measured to and from. A location with no parent is its
# own umbrella, same as before this column existed -- see
# scheduling.travel_minutes, which resolves every location to the root of its
# parent chain before any lookup. Guarded against cycles by
# location_parent_cycle rather than a foreign key, since SQLite can't express
# "not an ancestor of itself".
#
# is_online marks a location that has no travel from anywhere and does not
# count as "being" anywhere for the purpose of what the next commitment
# travels from -- see scheduling.travel_minutes and _context_before. A flag
# rather than matching the name "Online", so a feed that spells it differently
# still works once the location is flagged.
LOCATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS locations (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    address TEXT,
    travel_minutes_from_home INTEGER,
    notes TEXT,
    parent_location_id TEXT,
    is_online INTEGER NOT NULL DEFAULT 0
);
"""

# A location's regular opening hours, one row per weekday (0=Monday .. 6=Sunday,
# same convention as Python's date.weekday()). Separate rows rather than seven
# columns on `locations` so a location with irregular hours (e.g. closed
# Sundays) simply has no row for that weekday instead of a null pair.
LOCATION_HOURS_SCHEMA = """
CREATE TABLE IF NOT EXISTS location_hours (
    location_id TEXT NOT NULL,
    weekday INTEGER NOT NULL,
    opens TEXT,
    closes TEXT,
    PRIMARY KEY (location_id, weekday)
);
"""

# One-off exceptions to a location's regular hours -- a holiday closure, a
# special late night. Looked up by date rather than folded into
# location_hours because an override is inherently irregular: it applies once,
# not every week.
LOCATION_OVERRIDES_SCHEMA = """
CREATE TABLE IF NOT EXISTS location_overrides (
    id TEXT PRIMARY KEY,
    location_id TEXT NOT NULL,
    date TEXT NOT NULL,
    opens TEXT,
    closes TEXT,
    closed INTEGER NOT NULL DEFAULT 0
);
"""

# Measured or estimated travel time between two specific locations, overriding
# the cheap travel_minutes_from_home default when the scheduler needs to place
# a location-to-location trip rather than a trip from home.
LOCATION_TRAVEL_SCHEMA = """
CREATE TABLE IF NOT EXISTS location_travel (
    from_location_id TEXT NOT NULL,
    to_location_id TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    PRIMARY KEY (from_location_id, to_location_id)
);
"""

# A rule that spawns recurring tasks (e.g. "water the samples every 3 days").
# interval_days is how often; window_days is how much slack the scheduler has
# around the ideal date before a recurrence counts as slipped, since "every 3
# days" placed at the exact same hour every time would fight with everything
# else on the calendar.
RECURRENCE_RULES_SCHEMA = """
CREATE TABLE IF NOT EXISTS recurrence_rules (
    id TEXT PRIMARY KEY,
    interval_days INTEGER NOT NULL,
    window_days INTEGER NOT NULL DEFAULT 1,
    preferred_time TEXT,
    active INTEGER NOT NULL DEFAULT 1
);
"""

# A named source of material (a shop, a library, a supplier's site) worth
# knowing about while working, global rather than per project the same way
# styles and palettes are -- a resource discovered on one project is worth
# keeping around for the next.
RESOURCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    location_id TEXT,
    url TEXT,
    notes TEXT,
    date_added TEXT NOT NULL
);
"""

# What a resource actually has -- specific items worth remembering, each with
# its own free-text tags. A resource is a place; its items are why it's worth
# the trip.
RESOURCE_ITEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS resource_items (
    resource_id TEXT NOT NULL,
    item TEXT NOT NULL,
    tags TEXT,
    PRIMARY KEY (resource_id, item)
);
"""

# Which resources a task is a trip for. A plain edge table, exactly like
# task_dependencies -- a shop run can be for several resources at once, and a
# resource feeds many tasks over a project's life. Clears with the task (it is
# working data, not the resource itself); see SCHEDULE_DATA_TABLES.
TASK_RESOURCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_resources (
    task_id TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    PRIMARY KEY (task_id, resource_id)
);
"""

# An imported assignment brief. `extracted` is a JSON envelope:
#   {"extraction": <what briefs.analyse produced>, "applied": <null | summary>}
# The extraction is the durable record of what Claude read out of the PDF, kept
# independent of deliverables.spec (which is the possibly hand-edited result) so
# a re-import can be diffed against it. `applied` is written once the review
# sheet is approved -- {at, deliverables:[{id,title}], tasks:[...],
# commitments:[...], discarded:[...]} -- so the next import can show what was
# accepted last time. Its shape is expected to move, same reasoning as
# deliverables.spec, which is why it is one JSON column and not several.
BRIEFS_SCHEMA = """
CREATE TABLE IF NOT EXISTS briefs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    filepath TEXT,
    extracted TEXT,
    imported_at TEXT NOT NULL
);
"""

# A document that isn't the brief itself but names real preparation work with
# a hard date -- a workshop and materials list, a reading list, a technical
# handout. A project may carry several (unlike briefs: one per project), so
# this is its own table rather than a second row shape crammed into briefs.
#
# `extracted` is the same envelope shape as briefs.extracted:
#   {"extraction": <what supporting_docs.analyse produced>, "applied": <null | summary>}
# but there is no diff/reset machinery here -- a supporting document is not
# re-imported as a diff (see supporting_docs.py's module docstring); apply
# always creates fresh rows, and starting over means deleting the document.
SUPPORTING_DOCUMENTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS supporting_documents (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    filename TEXT,
    extracted TEXT,
    imported_at TEXT NOT NULL
);
"""

# The user's own regular working hours, one row per weekday (same 0=Monday
# convention as LOCATION_HOURS_SCHEMA) -- global rather than per-location,
# since this is when the user could work at all, before location or
# commitment availability narrows it further. No row for a weekday means no
# working hours that day, same "absence is the closed case" convention as
# location_hours.
WORKING_HOURS_SCHEMA = """
CREATE TABLE IF NOT EXISTS working_hours (
    weekday INTEGER PRIMARY KEY,
    opens TEXT,
    closes TEXT
);
"""

# A second weekly band, same shape and same "absence means no hours that day"
# convention as working_hours, for chores rather than project/university work
# (see TASKS_SCHEMA.is_domestic). Kept as its own table rather than a second
# pair of columns on working_hours because the two are resized independently
# -- widening Saturday's working hours says nothing about Saturday's domestic
# hours.
DOMESTIC_HOURS_SCHEMA = """
CREATE TABLE IF NOT EXISTS domestic_hours (
    weekday INTEGER PRIMARY KEY,
    opens TEXT,
    closes TEXT
);
"""

# A per-date resize of either weekly band -- a working day that runs late, a
# domestic morning lost to a delivery. `band` is 'working' or 'domestic',
# naming which weekly table this row narrows or widens for one date; `off`
# closes the band outright for that date, the same closed-for-the-day
# convention LOCATION_OVERRIDES_SCHEMA uses. One table for both bands rather
# than two, since a date override is otherwise identical either way and a
# UI editing one band's calendar has no reason to know the other exists.
HOURS_OVERRIDES_SCHEMA = """
CREATE TABLE IF NOT EXISTS hours_overrides (
    id TEXT PRIMARY KEY,
    date TEXT NOT NULL,
    band TEXT NOT NULL,
    opens TEXT,
    closes TEXT,
    off INTEGER NOT NULL DEFAULT 0
);
"""

HOURS_BANDS = ("working", "domestic")

# One row per day: how much the scheduler thinks is available, and how much
# energy is likely on hand -- inferred_energy from patterns in past actuals,
# manual_energy when the user overrides that guess for a specific day (an
# early night, a rough morning). Keyed by date rather than attached to
# anything else because capacity is a property of the day, not of any one
# task or commitment on it.
DAILY_CAPACITY_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_capacity (
    date TEXT PRIMARY KEY,
    inferred_energy INTEGER,
    manual_energy INTEGER,
    available_minutes INTEGER
);
"""

# The idempotency ledger for mutations replayed off the phone's offline queue
# (static/schedule/offline-queue.js). A flaky connection often leaves the phone
# unable to tell a request that never landed from a response it never got, so
# it resends; every queued action carries a client-generated id, and the first
# time this server applies one it records the id here with the exact JSON body
# it returned. A resend of the same id then replays that stored response
# instead of running the handler a second time -- which is what makes
# completing, editing or creating a task safe to send twice (see app.py's
# `idempotent`). This is NOT the queue: the queue lives on the phone and is a
# transit buffer only (SCHEDULE_SCOPE.md's "offline queue"). This table is just
# a short memory of what has already been done, on the authoritative side.
CLIENT_OPERATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS client_operations (
    client_id TEXT PRIMARY KEY,
    response_json TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""

# A single row of global preferences behind the suggested-bedtime marker (see
# scheduling.suggested_bedtime) -- sleep_target_minutes and
# morning_routine_minutes are the two terms subtracted from tomorrow's first
# commitment or scheduled block to land on tonight's marker,
# bedtime_notifications_enabled is whether the week/day view should ask for
# (or use) permission to fire a browser Notification when that time arrives.
# Singleton, same delete-then-insert convention as ICS_FEED_SCHEMA -- there is
# only ever one row, so no id column to key it on.
#
# default_location_umbrella_id is the parent ics_import.py hangs a newly
# created location under when a feed's `site` has never been seen before --
# nullable, since a user who hasn't set one just gets a parentless
# (self-umbrella) location, same as before this column existed.
#
# cohort_group is which of an institution's parallel teaching groups the user
# is in (Westminster splits this cohort into "gp3" / "gp4"). Free text, not an
# enum -- next year's export may label them differently. ics_import.py reads it
# at sync time to pick the right room from a multi-group session and to mark
# sessions that belong to a different group as not counting against capacity.
# NULL / "" means "not set", and every session then applies to the user.
SCHEDULE_SETTINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_settings (
    sleep_target_minutes INTEGER NOT NULL,
    morning_routine_minutes INTEGER NOT NULL,
    bedtime_notifications_enabled INTEGER NOT NULL DEFAULT 0,
    default_location_umbrella_id TEXT,
    cohort_group TEXT,
    month_view TEXT
);
"""

DEFAULT_SLEEP_TARGET_MINUTES = 8 * 60
DEFAULT_MORNING_ROUTINE_MINUTES = 30
# Which of the month page's two drawings was last used -- the analytical plan
# or the axonometric sheet (static/schedule/axonometric.js). A remembered view,
# so it belongs in SQLite like every other preference the user set on purpose
# rather than in localStorage (CLAUDE.md hard rule 2).
MONTH_VIEWS = ("plan", "axonometric")
DEFAULT_MONTH_VIEW = "plan"

# Task categories: user-named, coloured tags a task can carry any number of
# (University, Fashion projects, Life admin...). They exist so one task list
# can be shared with the personal dashboard and filtered by area of life,
# without overloading project_id -- a task's project is where its work lives,
# its categories are how the person groups their week. Many-to-many on
# purpose: "email the tutor about the toile" is both University and Email
# follow-ups.
#
# auto_key marks the few categories the app assigns by itself when a task is
# created with no categories given: 'project' (the task has a project),
# 'domestic' (is_domestic) and 'email' (made from an email by the dashboard).
# Keyed rather than matched by name so renaming "Fashion projects" keeps the
# behaviour. Deleting a category only removes its links; tasks stay.
CATEGORIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    colour TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    auto_key TEXT UNIQUE
)
"""

TASK_CATEGORIES_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_categories (
    task_id TEXT NOT NULL,
    category_id TEXT NOT NULL,
    PRIMARY KEY (task_id, category_id)
)
"""

# Seeded once, into an empty table, so a fresh install has the five the
# person chose; after that the list is theirs to edit.
DEFAULT_CATEGORIES = (
    ("University", "#3f5f8a", None),
    ("Fashion projects", "#8a3f6b", "project"),
    ("Life admin", "#5f7a3f", "domestic"),
    ("Email follow-ups", "#a0682c", "email"),
    ("Money", "#2f7a6b", None),
)

SCHEDULE_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_deliverable ON tasks(deliverable_id)",
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)",
    "CREATE INDEX IF NOT EXISTS idx_task_categories_category ON task_categories(category_id)",
    "CREATE INDEX IF NOT EXISTS idx_scheduled_blocks_task ON scheduled_blocks(task_id)",
    "CREATE INDEX IF NOT EXISTS idx_scheduled_blocks_start ON scheduled_blocks(start)",
    "CREATE INDEX IF NOT EXISTS idx_commitments_start ON commitments(start)",
    "CREATE INDEX IF NOT EXISTS idx_commitments_external_uid ON commitments(external_uid)",
    "CREATE INDEX IF NOT EXISTS idx_commitments_source ON commitments(source)",
    "CREATE INDEX IF NOT EXISTS idx_deliverables_project ON deliverables(project_id)",
    "CREATE INDEX IF NOT EXISTS idx_location_hours_location ON location_hours(location_id)",
)

# A task is only ever in one of these states. pending: not yet scheduled.
# scheduled: has a current scheduled_blocks row. done: finished. partial:
# worked on but not finished (see continues_task_id). abandoned: not going to
# happen.
TASK_STATUSES = ("pending", "scheduled", "done", "partial", "abandoned")

# See TASKS_SCHEMA above for why this is a different vocabulary from
# COMMITMENT_SUPPORT_LEVELS.
TASK_SUPPORT_LEVELS = ("needs", "prefers", "independent")
COMMITMENT_SUPPORT_LEVELS = ("priority", "ambient", "none")

# Every *_source column on tasks is one of these two values.
SOURCE_KINDS = ("user", "generated")


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with get_conn() as conn:
        conn.execute(SCHEMA)
        conn.execute(PROJECTS_SCHEMA)
        conn.execute(PROJECT_REFERENCES_SCHEMA)
        conn.execute(ANALYSES_SCHEMA)
        conn.execute(SIMILARITY_SCORES_SCHEMA)
        conn.execute(CAPTURES_SCHEMA)
        for ddl in CAPTURES_INDEXES:
            conn.execute(ddl)
        conn.execute(COLOUR_ANALYSIS_SCHEMA)
        for ddl in COLOUR_ANALYSIS_INDEXES:
            conn.execute(ddl)
        conn.execute(FOLDERS_SCHEMA)
        conn.execute(FOLDER_REFERENCES_SCHEMA)
        conn.execute(WIDGETS_SCHEMA)
        conn.execute(PROJECT_SETTINGS_SCHEMA)
        conn.execute(STYLES_SCHEMA)
        conn.execute(PALETTES_SCHEMA)
        conn.execute(LAYOUTS_SCHEMA)
        conn.execute(CANVAS_NODES_SCHEMA)
        conn.execute(CANVAS_EDGES_SCHEMA)
        conn.execute(PORTFOLIO_PAGES_SCHEMA)
        for ddl in PROJECT_SPACE_INDEXES:
            conn.execute(ddl)
        conn.execute(DELIVERABLES_SCHEMA)
        conn.execute(TASKS_SCHEMA)
        conn.execute(TASK_DEPENDENCIES_SCHEMA)
        conn.execute(TASK_ACTUALS_SCHEMA)
        conn.execute(SCHEDULED_BLOCKS_SCHEMA)
        conn.execute(COMMITMENTS_SCHEMA)
        conn.execute(ICS_FEED_SCHEMA)
        conn.execute(COMMITMENT_CLASSIFICATION_SCHEMA)
        conn.execute(LOCATIONS_SCHEMA)
        conn.execute(LOCATION_HOURS_SCHEMA)
        conn.execute(LOCATION_OVERRIDES_SCHEMA)
        conn.execute(LOCATION_TRAVEL_SCHEMA)
        conn.execute(RECURRENCE_RULES_SCHEMA)
        conn.execute(RESOURCES_SCHEMA)
        conn.execute(RESOURCE_ITEMS_SCHEMA)
        conn.execute(TASK_RESOURCES_SCHEMA)
        conn.execute(BRIEFS_SCHEMA)
        conn.execute(SUPPORTING_DOCUMENTS_SCHEMA)
        conn.execute(WORKING_HOURS_SCHEMA)
        conn.execute(DOMESTIC_HOURS_SCHEMA)
        conn.execute(HOURS_OVERRIDES_SCHEMA)
        conn.execute(DAILY_CAPACITY_SCHEMA)
        conn.execute(CLIENT_OPERATIONS_SCHEMA)
        conn.execute(SCHEDULE_SETTINGS_SCHEMA)
        conn.execute(CATEGORIES_SCHEMA)
        conn.execute(TASK_CATEGORIES_SCHEMA)
        if conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0] == 0:
            for i, (name, colour, auto_key) in enumerate(DEFAULT_CATEGORIES):
                conn.execute(
                    "INSERT INTO categories (id, name, colour, position, auto_key) VALUES (?, ?, ?, ?, ?)",
                    (str(uuid.uuid4()), name, colour, i, auto_key),
                )
        # Runs before SCHEDULE_INDEXES below: it rebuilds scheduled_blocks
        # wholesale on an old database, which drops any index that already
        # existed on it. Running the index-creation loop after this one means
        # they're always (re)created against the table's final shape, instead
        # of being created here and then silently lost when the rebuild
        # replaces the table underneath them.
        _migrate_scheduled_blocks_task_id_nullable(conn)
        for ddl in SCHEDULE_INDEXES:
            conn.execute(ddl)
        # Migrate older databases created before these columns existed.
        for ddl in (
            "ALTER TABLE reference_items ADD COLUMN content_hash TEXT",
            "ALTER TABLE reference_items ADD COLUMN is_own_work INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE tasks ADD COLUMN is_domestic INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE commitments ADD COLUMN home_first INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE commitments ADD COLUMN prep_minutes INTEGER",
            "ALTER TABLE commitments ADD COLUMN location_name TEXT",
            "ALTER TABLE commitments ADD COLUMN travel_minutes INTEGER",
            "ALTER TABLE commitments ADD COLUMN meta TEXT",
            "ALTER TABLE commitments ADD COLUMN capacity_override INTEGER",
            "ALTER TABLE locations ADD COLUMN parent_location_id TEXT",
            "ALTER TABLE locations ADD COLUMN is_online INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE schedule_settings ADD COLUMN default_location_umbrella_id TEXT",
            "ALTER TABLE schedule_settings ADD COLUMN cohort_group TEXT",
            "ALTER TABLE schedule_settings ADD COLUMN month_view TEXT",
            "ALTER TABLE deliverables ADD COLUMN brief_id TEXT",
            "ALTER TABLE deliverables ADD COLUMN source_key TEXT",
            "ALTER TABLE tasks ADD COLUMN brief_id TEXT",
            "ALTER TABLE tasks ADD COLUMN source_key TEXT",
            "ALTER TABLE tasks ADD COLUMN sequence_position INTEGER",
            "ALTER TABLE categories ADD COLUMN backfilled_at TEXT",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass  # column already exists
        _migrate_text_widget_to_notepad(conn)
        _backfill_brief_provenance(conn)
        _backfill_task_categories(conn)


# One-off per category: tasks that existed before categories did were never
# auto-tagged, so they all read as uncategorised. Each auto category tags the
# untagged tasks its rule matches exactly once, then stamps backfilled_at.
# The stamp is what makes this safe on every boot: a task the person later
# leaves (or makes) uncategorised on purpose is never re-tagged behind their
# back. Only tasks with no categories at all are touched, so a choice the
# person already made always wins. Rules only, never the model.
_BACKFILL_MATCH = {
    "project": "t.project_id IS NOT NULL",
    "domestic": "t.is_domestic = 1",
}


def _backfill_task_categories(conn):
    pending = conn.execute(
        "SELECT id, auto_key FROM categories WHERE auto_key IS NOT NULL AND backfilled_at IS NULL"
    ).fetchall()
    if not pending:
        return
    # Decided against the state before this run, so a task matching two rules
    # (a domestic task in a project) gets both rather than only the first.
    untagged = {
        r[0]
        for r in conn.execute(
            "SELECT t.id FROM tasks t WHERE NOT EXISTS "
            "(SELECT 1 FROM task_categories tc WHERE tc.task_id = t.id)"
        )
    }
    stamp = datetime.now().isoformat(timespec="seconds")
    for cat_id, key in pending:
        match = _BACKFILL_MATCH.get(key)
        if match:
            for (task_id,) in conn.execute(f"SELECT t.id FROM tasks t WHERE {match}").fetchall():
                if task_id in untagged:
                    conn.execute(
                        "INSERT OR IGNORE INTO task_categories (task_id, category_id) VALUES (?, ?)",
                        (task_id, cat_id),
                    )
        conn.execute("UPDATE categories SET backfilled_at = ? WHERE id = ?", (stamp, cat_id))


# One-off: the `text` widget type was removed in favour of `notepad`, which
# offers the same per-selection rich text editing without the edit-mode
# gate that made the old widget unusable outside of layout editing. Their
# configs are the exact same shape -- { content, typography: { align },
# contentScale } -- so the conversion is a rename with nothing to carry
# across by hand: content, alignment and content scale all survive as-is.
# Nothing is lost.
#
# Not wrapped in try/except like the ALTER TABLE migrations above -- there is
# no operational error to guard against here, and the UPDATEs are naturally
# idempotent: once no row has type/config.type "text", both loops below find
# nothing and no-op, so this is safe to run on every boot rather than
# needing a one-time flag.
def _backfill_brief_provenance(conn):
    """One-off: link the deliverables and tasks that briefs created before the
    brief_id / source_key columns existed, so a re-import diffs against them
    instead of proposing a duplicate set.

    Best effort. brief_id comes from each brief's stored `applied` envelope,
    which already records the row ids that /apply made. source_key is matched
    back by title against that same brief's extraction, re-keyed through
    briefs.assign_source_keys -- a row whose title has since been hand-edited
    away keeps its brief_id (a reset still scopes it) with source_key NULL.
    The re-keyed extraction is written back so /diff and the review sheet see
    the keys too.

    Idempotent: a brief whose rows already carry brief_id and whose extraction
    is already keyed is skipped, so this is safe on every boot.
    """
    rows = conn.execute("SELECT id, extracted FROM briefs").fetchall()
    if not rows:
        return
    import briefs as _briefs  # lazy: avoids an import cycle at module load

    for br in rows:
        try:
            envelope = json.loads(br["extracted"]) if br["extracted"] else None
        except (TypeError, ValueError):
            continue
        if not isinstance(envelope, dict):
            continue

        extraction = envelope.get("extraction") or {}
        needs_keys = any(
            not item.get("source_key")
            for group in ("deliverables", "mandatory_activities")
            for item in extraction.get(group) or []
            if isinstance(item, dict)
        )
        applied = envelope.get("applied") or {}
        applied_deliverables = applied.get("deliverables") or []
        applied_tasks = applied.get("tasks") or []
        if not needs_keys and not applied_deliverables and not applied_tasks:
            continue

        _briefs.assign_source_keys(extraction)
        deliverable_key = {
            (d.get("title") or "").strip().lower(): d.get("source_key")
            for d in extraction.get("deliverables") or []
        }
        activity_key = {
            (a.get("title") or "").strip().lower(): a.get("source_key")
            for a in extraction.get("mandatory_activities") or []
        }

        changed = False
        for d in applied_deliverables:
            row = conn.execute(
                "SELECT brief_id, title FROM deliverables WHERE id = ?", (d.get("id"),)
            ).fetchone()
            if not row or row["brief_id"]:
                continue
            conn.execute(
                "UPDATE deliverables SET brief_id = ?, source_key = ? WHERE id = ?",
                (br["id"], deliverable_key.get((row["title"] or "").strip().lower()), d.get("id")),
            )
            changed = True

        for t in applied_tasks:
            row = conn.execute(
                "SELECT brief_id, title FROM tasks WHERE id = ?", (t.get("id"),)
            ).fetchone()
            if not row or row["brief_id"]:
                continue
            # Only mandatory-activity tasks have a reconstructable key; a
            # skeleton task's was positional. brief_id alone still scopes a reset.
            conn.execute(
                "UPDATE tasks SET brief_id = ?, source_key = ? WHERE id = ?",
                (br["id"], activity_key.get((row["title"] or "").strip().lower()), t.get("id")),
            )
            changed = True

        if needs_keys or changed:
            envelope["extraction"] = extraction
            conn.execute(
                "UPDATE briefs SET extracted = ? WHERE id = ?", (json.dumps(envelope), br["id"])
            )


def _migrate_text_widget_to_notepad(conn):
    conn.execute("UPDATE widgets SET type = 'notepad' WHERE type = 'text'")

    rows = conn.execute(
        "SELECT id, config FROM canvas_nodes WHERE kind = 'widget' AND config IS NOT NULL"
    ).fetchall()
    for row in rows:
        try:
            config = json.loads(row["config"])
        except (TypeError, ValueError):
            continue
        if not isinstance(config, dict) or config.get("type") != "text":
            continue
        config["type"] = "notepad"
        conn.execute(
            "UPDATE canvas_nodes SET config = ? WHERE id = ?",
            (json.dumps(config), row["id"]),
        )


# One-off: scheduled_blocks.task_id used to be NOT NULL, from back when every
# block was either a task or a trip to one. A home-first prep/travel block
# belongs to a commitment instead, and a break belongs to neither, so both
# task_id and the new commitment_id have to be optional (see
# SCHEDULED_BLOCKS_SCHEMA). SQLite can't relax a NOT NULL constraint with
# ALTER TABLE, so an old table is rebuilt: renamed aside, recreated from the
# current schema, its rows copied across with commitment_id NULL (nothing
# before this session ever set it), then the old copy dropped. A fresh
# database created from SCHEDULED_BLOCKS_SCHEMA above already has the nullable
# column and never touches sqlite_master, so this is a no-op there.
def _migrate_scheduled_blocks_task_id_nullable(conn):
    # If scheduled_blocks_old is already there, a previous run of this
    # migration was interrupted (crash, kill, power loss) after the rename
    # but before the old copy was dropped -- it, not whatever is currently
    # named scheduled_blocks (which may be a half-finished rebuild), is the
    # real data. Finish from there instead of re-detecting from scratch.
    old_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'scheduled_blocks_old'"
    ).fetchone()
    if old_exists:
        conn.execute("DROP TABLE IF EXISTS scheduled_blocks")
    else:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'scheduled_blocks'"
        ).fetchone()
        if row is None or "task_id TEXT NOT NULL" not in row["sql"]:
            return  # already migrated, or a fresh database
        conn.execute("ALTER TABLE scheduled_blocks RENAME TO scheduled_blocks_old")

    conn.execute(SCHEDULED_BLOCKS_SCHEMA)
    conn.execute(
        """INSERT INTO scheduled_blocks
               (id, task_id, commitment_id, start, end, is_locked, kind, generated_at)
           SELECT id, task_id, NULL, start, end, is_locked, kind, generated_at
           FROM scheduled_blocks_old"""
    )
    conn.execute("DROP TABLE scheduled_blocks_old")


def insert_reference(
    ref_id, type_, filepath, title, source, tags, description, notes, content_hash=None, is_own_work=False
):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO reference_items
               (id, type, filepath, title, source, tags, description, notes, content_hash, is_own_work, date_added)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ref_id,
                type_,
                filepath,
                title,
                source,
                json.dumps(tags),
                description,
                notes,
                content_hash,
                1 if is_own_work else 0,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def find_by_content_hash(content_hash):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM reference_items WHERE content_hash = ?", (content_hash,)
        ).fetchone()
        return _row_to_dict(row) if row else None


def get_reference(ref_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM reference_items WHERE id = ?", (ref_id,)
        ).fetchone()
        return _row_to_dict(row) if row else None


def find_by_id_prefix(prefix):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM reference_items WHERE id LIKE ?", (f"{prefix}%",)
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


def list_references():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM reference_items ORDER BY date_added DESC"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


def get_references_by_ids(ids):
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM reference_items WHERE id IN ({placeholders})", ids
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


def update_reference_title(ref_id, title):
    with get_conn() as conn:
        conn.execute("UPDATE reference_items SET title = ? WHERE id = ?", (title, ref_id))


def update_reference_content_hash(ref_id, content_hash):
    """Repoint a reference at new file bytes without touching anything else
    about it -- used when a reference's own file is rewritten in place
    (currently: rotation)."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE reference_items SET content_hash = ? WHERE id = ?", (content_hash, ref_id)
        )


def find_titles_like(title):
    """Every existing title that is `title` itself, or `title` with anything
    appended -- the raw material for picking the next free " (N)" suffix.

    Deliberately over-fetches (a title of "Sketch" also pulls back "Sketch of
    a coat", which isn't a collision) rather than trying to express the exact
    "or has a numeric suffix" condition in SQL; the caller filters precisely
    with a regex against this list instead.
    """
    with get_conn() as conn:
        pattern = title.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = conn.execute(
            "SELECT title FROM reference_items WHERE title LIKE ? ESCAPE '\\'",
            (pattern,),
        ).fetchall()
        return [r["title"] for r in rows]


def delete_reference(ref_id):
    """Remove a reference and everything that points at it by id.

    Saved analyses keep their reference_ids as written, so an old transcript
    stays readable as the record of what was actually discussed -- deleted
    references simply drop out of the reference list it renders alongside.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM reference_items WHERE id = ?", (ref_id,))
        conn.execute("DELETE FROM project_references WHERE reference_id = ?", (ref_id,))
        conn.execute("DELETE FROM colour_analysis WHERE reference_id = ?", (ref_id,))
        conn.execute(
            "DELETE FROM similarity_scores WHERE reference_id_a = ? OR reference_id_b = ?",
            (ref_id, ref_id),
        )
        conn.execute("DELETE FROM folder_references WHERE reference_id = ?", (ref_id,))
        # A canvas node for a reference has nothing left to draw once the
        # reference is gone, so it goes too -- and its edges with it, before the
        # nodes disappear and leave the edges pointing at nothing.
        conn.execute(
            """DELETE FROM canvas_edges WHERE source_node_id IN
                   (SELECT id FROM canvas_nodes WHERE reference_id = ?)
               OR target_node_id IN
                   (SELECT id FROM canvas_nodes WHERE reference_id = ?)""",
            (ref_id, ref_id),
        )
        conn.execute("DELETE FROM canvas_nodes WHERE reference_id = ?", (ref_id,))
        # A page on a spread is different: the slot stays, empty, because the
        # spread's pagination is the document. Removing the page would quietly
        # renumber everything after it. Only a spread not yet migrated to
        # staged pages (portfolio.migrate_spread_references) still names a
        # reference, but when one does this is still the right thing to do.
        _empty_spread_pages(conn, "reference_id", ref_id)


def _empty_spread_pages(conn, field, value):
    """Empty every spread slot whose `field` (reference_id for an archive
    reference, page_id for a staged page) is `value`, keeping the slot -- and
    its fit, but not a crop chosen for an image that is no longer there."""
    rows = conn.execute(
        "SELECT id, config FROM canvas_nodes WHERE kind = 'pages' AND config LIKE ?",
        (f"%{value}%",),
    ).fetchall()
    for row in rows:
        try:
            config = json.loads(row["config"])
        except (TypeError, ValueError):
            continue
        changed = False
        for page in (config or {}).get("pages") or []:
            if isinstance(page, dict) and page.get(field) == value:
                page[field] = None
                page.pop("crop", None)
                changed = True
        if changed:
            conn.execute(
                "UPDATE canvas_nodes SET config = ? WHERE id = ?", (json.dumps(config), row["id"])
            )


def _row_to_dict(row):
    d = dict(row)
    d["tags"] = json.loads(d["tags"]) if d["tags"] else []
    d["is_own_work"] = bool(d["is_own_work"])
    return d


def create_project(project_id, title, description=None):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO projects (id, title, description, date_created) VALUES (?, ?, ?, ?)",
            (project_id, title, description, datetime.now(timezone.utc).isoformat()),
        )


def list_projects():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM projects ORDER BY date_created DESC").fetchall()
        return [dict(r) for r in rows]


def get_project(project_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return dict(row) if row else None


def update_project(project_id, title, description=None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE projects SET title = ?, description = ? WHERE id = ?",
            (title, description, project_id),
        )


def delete_project(project_id):
    """Delete a project, the list of which references belonged to it, the
    analyses saved against it, and its whole project space.

    The references themselves are untouched -- a project is a grouping, so
    deleting one means "forget this grouping", not "delete this work". The
    project space is the opposite: folders, widget layout, settings and canvas
    only ever meant anything inside this project, so nothing about them can
    outlive it.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        conn.execute("DELETE FROM project_references WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM analyses WHERE project_id = ?", (project_id,))
        # Unfile before the folders go, since folder_references is only
        # reachable from the project through them.
        conn.execute(
            """DELETE FROM folder_references WHERE folder_id IN
                   (SELECT id FROM folders WHERE project_id = ?)""",
            (project_id,),
        )
        conn.execute("DELETE FROM folders WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM widgets WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM project_settings WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM canvas_nodes WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM canvas_edges WHERE project_id = ?", (project_id,))
        # The rows only; the files are the caller's to remove (portfolio.
        # delete_project_pages), since this module never touches the disk.
        conn.execute("DELETE FROM portfolio_pages WHERE project_id = ?", (project_id,))
        # Schedule: deliverables and briefs only ever meant anything inside this
        # project, so they go with it -- same reasoning as the project space
        # above. Tasks are different (see TASKS_SCHEMA): the work may still
        # matter with no project behind it, so a task survives with project_id
        # cleared. Its deliverable_id has to be cleared first, before the
        # deliverable it points at disappears out from under it.
        conn.execute(
            """UPDATE tasks SET deliverable_id = NULL WHERE deliverable_id IN
                   (SELECT id FROM deliverables WHERE project_id = ?)""",
            (project_id,),
        )
        conn.execute("DELETE FROM deliverables WHERE project_id = ?", (project_id,))
        conn.execute("UPDATE tasks SET project_id = NULL WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM briefs WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM supporting_documents WHERE project_id = ?", (project_id,))


def count_project_references(project_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM project_references WHERE project_id = ?", (project_id,)
        ).fetchone()
        return row["c"]


def list_project_references(project_id, limit=None):
    """References in a project, most-recently-added-to-the-project first.

    `limit` caps how many rows come back -- used to fetch just enough for
    the horizontal preview bar without pulling in a whole large project.
    """
    query = """
        SELECT reference_items.* FROM reference_items
        JOIN project_references ON reference_items.id = project_references.reference_id
        WHERE project_references.project_id = ?
        ORDER BY project_references.date_added DESC
    """
    params = [project_id]
    if limit is not None:
        query += " LIMIT ?"
        params.append(limit)
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [_row_to_dict(r) for r in rows]


def add_reference_to_project(project_id, reference_id):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO project_references (project_id, reference_id, date_added) VALUES (?, ?, ?)",
            (project_id, reference_id, datetime.now(timezone.utc).isoformat()),
        )


def remove_reference_from_project(project_id, reference_id):
    """Drop a reference from a project, and from every one of that project's
    folders with it -- a folder is a view over its project's references, so a
    reference that's no longer in the project can't legitimately stay filed in
    a folder that belongs to it."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM project_references WHERE project_id = ? AND reference_id = ?",
            (project_id, reference_id),
        )
        conn.execute(
            """DELETE FROM folder_references WHERE reference_id = ? AND folder_id IN
                   (SELECT id FROM folders WHERE project_id = ?)""",
            (reference_id, project_id),
        )


def save_analysis(analysis_id, project_id, reference_ids, transcript):
    """Create or update a saved analysis conversation.

    Reuses the same id the live conversation was already assigned (from
    starting the analysis), so clicking Save again later in the same
    conversation just refreshes the saved snapshot rather than duplicating
    it -- date_created is left untouched by the update.
    """
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO analyses (id, project_id, reference_ids, transcript, date_created)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   reference_ids = excluded.reference_ids,
                   transcript = excluded.transcript""",
            (
                analysis_id,
                project_id,
                json.dumps(reference_ids),
                json.dumps(transcript),
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def list_analyses_for_project(project_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM analyses WHERE project_id = ? ORDER BY date_created DESC", (project_id,)
        ).fetchall()
        return [_analysis_to_dict(r) for r in rows]


def get_analysis(analysis_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM analyses WHERE id = ?", (analysis_id,)).fetchone()
        return _analysis_to_dict(row) if row else None


def _analysis_to_dict(row):
    d = dict(row)
    d["reference_ids"] = json.loads(d["reference_ids"])
    d["transcript"] = json.loads(d["transcript"])
    return d


def save_similarity_scores(pairs):
    """Replace all stored pairwise similarity scores with a fresh full set.

    `pairs` is a list of (reference_id_a, reference_id_b, score) tuples.
    Always a full wipe-and-recompute, done in one transaction -- "similarity
    across the whole library right now" doesn't mean much as a partial
    update once references have been added or removed since the last run.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute("DELETE FROM similarity_scores")
        conn.executemany(
            """INSERT INTO similarity_scores (reference_id_a, reference_id_b, score, computed_at)
               VALUES (?, ?, ?, ?)""",
            [(a, b, score, now) for a, b, score in pairs],
        )


def get_similarity_scores_meta():
    """(count, most recent computed_at) -- a cheap summary for a status line
    without pulling every stored score back."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS c, MAX(computed_at) AS latest FROM similarity_scores"
        ).fetchone()
        return row["c"], row["latest"]


def list_similarity_scores():
    """All stored pairwise scores. Not consumed anywhere in the app yet --
    kept accessible here for a future feature (e.g. a 3D similarity graph)."""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM similarity_scores").fetchall()
        return [dict(r) for r in rows]


def create_capture(capture_id, kind, envelope, source_url=None, canonical_url=None,
                   image_url=None, domain=None):
    """Record an incoming capture as queued. Written before any slow work so
    the capture is durable from the moment the request is accepted."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO captures
               (id, status, reference_id, error, kind, source_url, canonical_url,
                image_url, domain, envelope, created_at, updated_at)
               VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                capture_id,
                CAPTURE_QUEUED,
                kind,
                source_url,
                canonical_url,
                image_url,
                domain,
                json.dumps(envelope),
                now,
                now,
            ),
        )


def get_capture(capture_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM captures WHERE id = ?", (capture_id,)).fetchone()
        return _capture_to_dict(row) if row else None


def update_capture(capture_id, status, reference_id=None, error=None):
    with get_conn() as conn:
        conn.execute(
            """UPDATE captures
               SET status = ?, reference_id = ?, error = ?, updated_at = ?
               WHERE id = ?""",
            (status, reference_id, error, datetime.now(timezone.utc).isoformat(), capture_id),
        )


def find_captures_by_urls(image_url=None, canonical_url=None, source_url=None):
    """Captures already recorded for any of these URLs, newest first.

    Only rows that actually got somewhere count as a prior capture -- a failed
    attempt shouldn't make the extension claim the reference already exists.
    """
    clauses, params = [], []
    if image_url:
        clauses.append("image_url = ?")
        params.append(image_url)
    if canonical_url:
        clauses.append("canonical_url = ?")
        params.append(canonical_url)
    if source_url:
        clauses.append("source_url = ?")
        params.append(source_url)
    if not clauses:
        return []

    keep = (CAPTURE_DONE, CAPTURE_DUPLICATE, *CAPTURE_PENDING_STATUSES)
    placeholders = ",".join("?" for _ in keep)
    query = (
        f"SELECT * FROM captures WHERE ({' OR '.join(clauses)}) "
        f"AND status IN ({placeholders}) ORDER BY created_at DESC"
    )
    with get_conn() as conn:
        rows = conn.execute(query, [*params, *keep]).fetchall()
        return [_capture_to_dict(r) for r in rows]


def list_pending_captures():
    """Captures still queued or mid-flight -- re-queued on boot so a restart
    part-way through ingestion doesn't silently drop them."""
    placeholders = ",".join("?" for _ in CAPTURE_PENDING_STATUSES)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM captures WHERE status IN ({placeholders}) ORDER BY created_at",
            CAPTURE_PENDING_STATUSES,
        ).fetchall()
        return [_capture_to_dict(r) for r in rows]


def _capture_to_dict(row):
    d = dict(row)
    d["envelope"] = json.loads(d["envelope"]) if d["envelope"] else {}
    return d


# --- Colour analysis --------------------------------------------------------


def save_colour_analysis(reference_id, version, content_hash, profile_json):
    """Store (or replace) one reference's colour profile."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO colour_analysis
                   (reference_id, version, content_hash, profile, computed_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(reference_id) DO UPDATE SET
                   version = excluded.version,
                   content_hash = excluded.content_hash,
                   profile = excluded.profile,
                   computed_at = excluded.computed_at""",
            (
                reference_id,
                version,
                content_hash,
                profile_json,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def update_colour_analysis_content_hash(reference_id, content_hash):
    """Carry a stored colour profile forward onto new file bytes without
    recomputing it -- for a change that doesn't touch the palette (currently:
    rotation). A no-op if there's no analysis yet; list_references_needing_colour
    picks that case up on its own regardless."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE colour_analysis SET content_hash = ? WHERE reference_id = ?",
            (content_hash, reference_id),
        )


def get_colour_analysis(reference_id, version=None):
    """One reference's stored analysis, or None.

    Passing `version` returns nothing for a row computed by a different
    algorithm version -- a stale profile is not a usable cache hit, and
    quietly comparing across versions would produce meaningless scores.
    """
    query = "SELECT * FROM colour_analysis WHERE reference_id = ?"
    params = [reference_id]
    if version is not None:
        query += " AND version = ?"
        params.append(version)
    with get_conn() as conn:
        row = conn.execute(query, params).fetchone()
        return dict(row) if row else None


def get_colour_analyses(reference_ids, version=None):
    """Analyses for many references at once, as {reference_id: row}."""
    if not reference_ids:
        return {}
    placeholders = ",".join("?" for _ in reference_ids)
    query = f"SELECT * FROM colour_analysis WHERE reference_id IN ({placeholders})"
    params = list(reference_ids)
    if version is not None:
        query += " AND version = ?"
        params.append(version)
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return {r["reference_id"]: dict(r) for r in rows}


def list_colour_analyses(version=None, exclude_ids=None, include_ids=None):
    """Every stored analysis, for a whole-archive colour search.

    Returns rows rather than a generator because the caller scores all of
    them; the profiles are small (a handful of palette entries and short
    histograms), so this stays cheap at archive scale.

    `include_ids` narrows the set to those references (a project's own, say)
    and intersects with `exclude_ids` rather than overriding it, so a caller
    can scope and exclude at once. `None` means "no restriction"; an empty
    collection means an empty set, and correctly returns nothing -- the two
    are not the same question.
    """
    query = "SELECT reference_id, profile FROM colour_analysis"
    params = []
    if version is not None:
        query += " WHERE version = ?"
        params.append(version)
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()

    exclude = set(exclude_ids or [])
    include = None if include_ids is None else set(include_ids)
    return [
        (r["reference_id"], r["profile"])
        for r in rows
        if r["reference_id"] not in exclude and (include is None or r["reference_id"] in include)
    ]


def list_references_needing_colour(version, limit=None, image_exts=None):
    """Image references with no current-version analysis -- the backfill queue.

    A reference qualifies if it has no row at all, if its row was computed by
    an older algorithm version, or if its file hash has changed since (the
    image was replaced). Text and PDF references are skipped: colour search
    is about pictures, and a .txt has no palette.
    """
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT r.id, r.filepath, r.content_hash
               FROM reference_items r
               LEFT JOIN colour_analysis c ON c.reference_id = r.id
               WHERE r.type = 'image'
                 AND (c.reference_id IS NULL
                      OR c.version != ?
                      OR (r.content_hash IS NOT NULL AND c.content_hash IS NOT r.content_hash))
               ORDER BY r.date_added DESC""",
            (version,),
        ).fetchall()

    out = [dict(r) for r in rows]
    if image_exts:
        out = [r for r in out if Path(r["filepath"]).suffix.lower() in image_exts]
    return out[:limit] if limit else out


def count_colour_analyses(version=None):
    query = "SELECT COUNT(*) AS c FROM colour_analysis"
    params = []
    if version is not None:
        query += " WHERE version = ?"
        params.append(version)
    with get_conn() as conn:
        return conn.execute(query, params).fetchone()["c"]


def count_image_references():
    with get_conn() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS c FROM reference_items WHERE type = 'image'"
        ).fetchone()["c"]


# --- Project spaces: seeding a new project -----------------------------------


def seed_project_defaults(project_id):
    """Give a brand new project its starting folders and widgets.

    The six folders are always the same starting lenses. Widgets always come
    from the baked-in DEFAULT_WIDGETS -- no project is consulted at creation
    time, so nothing a user does to any project (including deleting one
    called "Default Project Layout") can change what a new project starts
    with. Appearance is deliberately not seeded: a new project starts with no
    project_settings row and follows style.css's global theme, same as
    picking "Default" from the style picker (see appearance-panel.js).

    One transaction rather than many separate calls, so a project is never
    briefly visible with half a project space. Ids are minted here for the
    same reason -- the caller has no use for any of them.
    """
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.executemany(
            """INSERT INTO folders (id, project_id, name, position, is_default, date_created)
               VALUES (?, ?, ?, ?, 1, ?)""",
            [
                (str(uuid.uuid4()), project_id, name, position, now)
                for position, name in enumerate(DEFAULT_FOLDER_NAMES)
            ],
        )
        _insert_layout_widgets(conn, project_id, DEFAULT_WIDGETS, now)


def _insert_layout_widgets(conn, project_id, entries, now):
    """Insert a portable widget list (the shape DEFAULT_WIDGETS and a saved
    layout's `widgets` column both use) into a project, minting fresh ids and
    resolving each entry's `parent` -- an index into `entries` itself, never a
    real widget id -- to the newly minted id at that index.

    Only used for a brand new project (seed_project_defaults), which has no
    widgets yet to collide with. Loading a saved layout into a project that
    already has widgets is a client-side operation instead (see
    project/main.js's loadLayout) -- it has to decide what happens to the
    existing permanent widgets, which this helper has no notion of.
    """
    ids = [str(uuid.uuid4()) for _ in entries]
    conn.executemany(
        """INSERT INTO widgets
               (id, project_id, type, parent_id, x, y, w, h, locked, config,
                position, date_created)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (
                ids[position],
                project_id,
                entry["type"],
                ids[entry["parent"]] if entry.get("parent") is not None else None,
                entry["x"],
                entry["y"],
                entry["w"],
                entry["h"],
                1 if entry.get("locked") else 0,
                json.dumps(entry["config"]) if entry.get("config") is not None else None,
                position,
                now,
            )
            for position, entry in enumerate(entries)
        ],
    )


# --- Project spaces: folders -------------------------------------------------


def _next_position(conn, table, project_id):
    """One past the last position in this project, for appending.

    `table` is always a literal from this module -- never anything that came in
    over the wire -- so interpolating it is safe here.
    """
    row = conn.execute(
        f"SELECT MAX(position) AS m FROM {table} WHERE project_id = ?", (project_id,)
    ).fetchone()
    return 0 if row["m"] is None else row["m"] + 1


def create_folder(folder_id, project_id, name, position=None, is_default=False):
    """Add a folder to a project, appended last unless a position is given."""
    with get_conn() as conn:
        if position is None:
            position = _next_position(conn, "folders", project_id)
        conn.execute(
            """INSERT INTO folders (id, project_id, name, position, is_default, date_created)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                folder_id,
                project_id,
                name,
                position,
                1 if is_default else 0,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


# A folder always comes back with how much is filed in it, whether read one at
# a time or as a project's whole list -- the sidebar draws every folder with its
# count, and one grouped query beats a count call per folder.
_FOLDER_SELECT = """
    SELECT folders.*, COUNT(folder_references.reference_id) AS reference_count
    FROM folders
    LEFT JOIN folder_references ON folder_references.folder_id = folders.id
"""


def list_folders(project_id):
    """A project's folders in display order."""
    with get_conn() as conn:
        rows = conn.execute(
            _FOLDER_SELECT
            + """WHERE folders.project_id = ?
                 GROUP BY folders.id
                 ORDER BY folders.position, folders.date_created""",
            (project_id,),
        ).fetchall()
        return [_folder_to_dict(r) for r in rows]


def get_folder(folder_id):
    with get_conn() as conn:
        # The GROUP BY is what makes a missing folder come back as no row at
        # all; a bare aggregate would return one row of NULLs instead.
        row = conn.execute(
            _FOLDER_SELECT + "WHERE folders.id = ? GROUP BY folders.id", (folder_id,)
        ).fetchone()
        return _folder_to_dict(row) if row else None


def rename_folder(folder_id, name):
    with get_conn() as conn:
        conn.execute("UPDATE folders SET name = ? WHERE id = ?", (name, folder_id))


def move_folder(folder_id, position):
    """Move a folder to `position` among its siblings, renumbering them all.

    Positions are rewritten as a dense 0..n-1 run rather than nudged by one,
    because a drag that leaves gaps or ties makes the displayed order fall back
    on date_created -- which looks like the folder snapping back on reload.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT project_id FROM folders WHERE id = ?", (folder_id,)
        ).fetchone()
        if not row:
            return
        ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM folders WHERE project_id = ? ORDER BY position, date_created",
                (row["project_id"],),
            ).fetchall()
        ]
        ids.remove(folder_id)
        ids.insert(max(0, min(int(position), len(ids))), folder_id)
        conn.executemany(
            "UPDATE folders SET position = ? WHERE id = ?",
            [(i, fid) for i, fid in enumerate(ids)],
        )


def delete_folder(folder_id):
    """Delete a folder, unfile everything in it, and remove any folder widget
    that pointed at it.

    A folder widget (widgets/folder.js) is a shortcut seeded with this
    folder's id at creation time; once the folder is gone the shortcut has
    nowhere to point, so it goes too rather than sitting on the grid as a
    dead "Folder deleted" tile forever.

    Only the filing and the shortcut go. The references stay in the project
    and in the archive, exactly as when one is removed from a folder
    individually.
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT project_id FROM folders WHERE id = ?", (folder_id,)
        ).fetchone()
        conn.execute("DELETE FROM folder_references WHERE folder_id = ?", (folder_id,))
        conn.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
        if row:
            candidates = conn.execute(
                "SELECT id, config FROM widgets WHERE project_id = ? AND type = 'folder'",
                (row["project_id"],),
            ).fetchall()
            stale_ids = [
                w["id"]
                for w in candidates
                if w["config"] and json.loads(w["config"]).get("folder_id") == folder_id
            ]
            conn.executemany(
                "DELETE FROM widgets WHERE id = ?", [(wid,) for wid in stale_ids]
            )


def list_folder_references(folder_id):
    """The references filed in one folder, most recently filed first."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT reference_items.* FROM reference_items
               JOIN folder_references ON reference_items.id = folder_references.reference_id
               WHERE folder_references.folder_id = ?
               ORDER BY folder_references.date_added DESC""",
            (folder_id,),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


def add_references_to_folder(folder_id, reference_ids):
    """File references into a folder, ignoring any already there."""
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.executemany(
            """INSERT OR IGNORE INTO folder_references (folder_id, reference_id, date_added)
               VALUES (?, ?, ?)""",
            [(folder_id, rid, now) for rid in reference_ids],
        )


def remove_reference_from_folder(folder_id, reference_id):
    """Unfile one reference. Deliberately touches nothing but this one row --
    the reference keeps its project membership and its archive record, and stays
    in any other folder it was filed in."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM folder_references WHERE folder_id = ? AND reference_id = ?",
            (folder_id, reference_id),
        )


def _folder_to_dict(row):
    d = dict(row)
    d["is_default"] = bool(d["is_default"])
    return d


def list_folder_rollup():
    """Folder names rolled up across every project: how many distinct
    references sit under that name anywhere, and which projects contribute.

    Computed at read time, not stored -- a folder still belongs to exactly
    one project (see the `folders` table notes above). This is what lets a
    "Texture" folder in three different projects aggregate here without any
    row being shared between them, and without a global folders table.
    """
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT folders.name AS name,
                      projects.id AS project_id, projects.title AS project_title,
                      folder_references.reference_id AS reference_id
               FROM folders
               JOIN projects ON projects.id = folders.project_id
               LEFT JOIN folder_references ON folder_references.folder_id = folders.id"""
        ).fetchall()

    by_name = {}
    for row in rows:
        entry = by_name.setdefault(
            row["name"], {"name": row["name"], "ref_ids": set(), "projects": {}}
        )
        project = entry["projects"].setdefault(
            row["project_id"], {"id": row["project_id"], "title": row["project_title"], "ref_ids": set()}
        )
        if row["reference_id"]:
            entry["ref_ids"].add(row["reference_id"])
            project["ref_ids"].add(row["reference_id"])

    result = []
    for entry in by_name.values():
        projects = sorted(
            (
                {"id": p["id"], "title": p["title"], "count": len(p["ref_ids"])}
                for p in entry["projects"].values()
            ),
            key=lambda p: p["title"].lower(),
        )
        result.append(
            {
                "name": entry["name"],
                "reference_count": len(entry["ref_ids"]),
                "projects": projects,
            }
        )
    result.sort(key=lambda e: e["name"].lower())
    return result


def list_folder_rollup_references(name):
    """Every reference filed in any folder with this name, across every
    project, de-duplicated by reference id -- a reference in two projects'
    "Texture" folders appears once here."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT DISTINCT reference_items.*
               FROM reference_items
               JOIN folder_references ON reference_items.id = folder_references.reference_id
               JOIN folders ON folders.id = folder_references.folder_id
               WHERE folders.name = ?
               ORDER BY reference_items.date_added DESC""",
            (name,),
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


# --- Project spaces: widgets -------------------------------------------------


def create_widget(widget_id, project_id, type_, parent_id=None, x=0, y=0, w=1, h=1,
                  config=None, position=None, locked=False):
    with get_conn() as conn:
        if position is None:
            position = _next_position(conn, "widgets", project_id)
        conn.execute(
            """INSERT INTO widgets
                   (id, project_id, type, parent_id, x, y, w, h, locked, config,
                    position, date_created)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                widget_id,
                project_id,
                type_,
                parent_id,
                x,
                y,
                w,
                h,
                1 if locked else 0,
                json.dumps(config) if config is not None else None,
                position,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def list_widgets(project_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM widgets WHERE project_id = ? ORDER BY position, date_created",
            (project_id,),
        ).fetchall()
        return [_widget_to_dict(r) for r in rows]


def get_widget(widget_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM widgets WHERE id = ?", (widget_id,)).fetchone()
        return _widget_to_dict(row) if row else None


def save_widget_layout(project_id, entries):
    """Commit a whole homepage layout in one transaction.

    Layout only. Widgets are created and deleted through their own routes, so an
    id that isn't already in this project is skipped rather than inserted --
    otherwise a stale editor tab could resurrect a widget the user had deleted,
    or write one project's widget into another. Returns how many were updated.
    """
    with get_conn() as conn:
        known = {
            r["id"]
            for r in conn.execute(
                "SELECT id FROM widgets WHERE project_id = ?", (project_id,)
            ).fetchall()
        }
        updated = 0
        for index, entry in enumerate(entries):
            widget_id = entry.get("id")
            if widget_id not in known:
                continue
            conn.execute(
                """UPDATE widgets
                   SET parent_id = ?, x = ?, y = ?, w = ?, h = ?, locked = ?, position = ?
                   WHERE id = ?""",
                (
                    entry.get("parent_id"),
                    entry.get("x"),
                    entry.get("y"),
                    entry.get("w"),
                    entry.get("h"),
                    1 if entry.get("locked") else 0,
                    # Falling back to the payload's own order means the editor
                    # doesn't have to renumber before saving.
                    entry.get("position", index),
                    widget_id,
                ),
            )
            # A widget's config belongs to the widget, not the layout editor, so
            # it's only touched when the payload actually carries one.
            if "config" in entry:
                config = entry["config"]
                conn.execute(
                    "UPDATE widgets SET config = ? WHERE id = ?",
                    (json.dumps(config) if config is not None else None, widget_id),
                )
            updated += 1
        return updated


def delete_widget(widget_id):
    """Delete a widget, and anything inside it if it was a container.

    Children go rather than falling back to the grid: their x/y are cells within
    the container, so on the grid they would land somewhere arbitrary and
    overlap whatever is already there.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM widgets WHERE parent_id = ?", (widget_id,))
        conn.execute("DELETE FROM widgets WHERE id = ?", (widget_id,))


def _widget_to_dict(row):
    d = dict(row)
    d["config"] = json.loads(d["config"]) if d["config"] else None
    d["locked"] = bool(d["locked"])
    return d


# --- Project spaces: settings ------------------------------------------------


def get_project_settings(project_id):
    """A project's settings, or {} for a project that has never saved any."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT settings FROM project_settings WHERE project_id = ?", (project_id,)
        ).fetchone()
        return json.loads(row["settings"]) if row else {}


def save_project_settings(project_id, settings):
    """Replace a project's settings wholesale.

    A whole-blob write rather than a merge: the frontend holds the complete
    settings object anyway, and merging would make removing a key impossible.
    """
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO project_settings (project_id, settings) VALUES (?, ?)
               ON CONFLICT(project_id) DO UPDATE SET settings = excluded.settings""",
            (project_id, json.dumps(settings)),
        )


# --- Styles: saved appearance presets, global ---------------------------------


def _style_to_dict(row):
    d = dict(row)
    d["settings"] = json.loads(d["settings"]) if d["settings"] else {}
    return d


def list_styles():
    """Every saved style, newest first."""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM styles ORDER BY date_created DESC").fetchall()
        return [_style_to_dict(r) for r in rows]


def get_style(style_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM styles WHERE id = ?", (style_id,)).fetchone()
        return _style_to_dict(row) if row else None


def create_style(style_id, name, settings):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO styles (id, name, settings, date_created) VALUES (?, ?, ?, ?)""",
            (style_id, name, json.dumps(settings), datetime.now(timezone.utc).isoformat()),
        )


def update_style(style_id, name=None, settings=None):
    """Rename a style, replace its settings, or both."""
    with get_conn() as conn:
        if name is not None:
            conn.execute("UPDATE styles SET name = ? WHERE id = ?", (name, style_id))
        if settings is not None:
            conn.execute(
                "UPDATE styles SET settings = ? WHERE id = ?",
                (json.dumps(settings), style_id),
            )


def delete_style(style_id):
    """Delete a style. Projects store their own resolved settings copy in
    project_settings, not a reference to this row, so nothing else needs
    cleaning up -- a project that was using this style keeps looking exactly
    as it did."""
    with get_conn() as conn:
        conn.execute("DELETE FROM styles WHERE id = ?", (style_id,))


# --- Palettes: saved colour palettes, global -----------------------------------


def _palette_to_dict(row):
    d = dict(row)
    d["profile"] = json.loads(d["profile"]) if d["profile"] else {}
    return d


def list_palettes():
    """Every saved palette, newest first."""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM palettes ORDER BY date_created DESC").fetchall()
        return [_palette_to_dict(r) for r in rows]


def get_palette(palette_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM palettes WHERE id = ?", (palette_id,)).fetchone()
        return _palette_to_dict(row) if row else None


def create_palette(palette_id, name, profile, source=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO palettes (id, name, profile, source, date_created)
               VALUES (?, ?, ?, ?, ?)""",
            (palette_id, name, json.dumps(profile), source, datetime.now(timezone.utc).isoformat()),
        )


def delete_palette(palette_id):
    """Delete a palette. A style already generated from it keeps its own
    resolved settings copy (style_gen.generate_style's output, saved through
    create_style same as any hand-made style), so nothing else needs
    cleaning up."""
    with get_conn() as conn:
        conn.execute("DELETE FROM palettes WHERE id = ?", (palette_id,))


# --- Layouts: saved widget arrangements, global -------------------------------
#
# A layout is a named, portable snapshot of one project's widgets -- type,
# geometry, config and parent nesting -- captured at save time and never
# touched again by anything that happens to the source project afterwards.
# There is deliberately no project_id column and no widget id anywhere in
# `widgets`: nesting is expressed as an index into the entry list itself (see
# capture_layout_widgets), so a layout stays fully usable after the project it
# came from is deleted. Applying a layout to a project (as opposed to saving
# or renaming one) is a client-side operation -- see project/main.js's
# loadLayout -- because it has to decide what happens to the destination
# project's existing permanent widgets, which no amount of data modelling
# here can express.


def capture_layout_widgets(project_id):
    """This project's widgets, in the portable shape a layout stores.

    Each entry carries what the widget looks like (type, x/y/w/h, locked,
    config) and where it sits in the nesting -- `parent`, the index of its
    parent *within this same list*, or None on the grid. That index is the
    only thing standing in for parent_id: it means nothing outside the list
    it was built from, which is exactly what makes the result independent of
    both this project and these widgets' real ids.
    """
    rows = list_widgets(project_id)
    index_by_id = {row["id"]: position for position, row in enumerate(rows)}
    return [
        {
            "type": row["type"],
            "x": row["x"],
            "y": row["y"],
            "w": row["w"],
            "h": row["h"],
            "locked": row["locked"],
            "config": row["config"],
            "parent": index_by_id.get(row["parent_id"]),
        }
        for row in rows
    ]


def _layout_to_dict(row):
    d = dict(row)
    d["widgets"] = json.loads(d["widgets"]) if d["widgets"] else []
    return d


def list_layouts():
    """Every saved layout, newest first."""
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM layouts ORDER BY date_created DESC").fetchall()
        return [_layout_to_dict(r) for r in rows]


def get_layout(layout_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM layouts WHERE id = ?", (layout_id,)).fetchone()
        return _layout_to_dict(row) if row else None


def create_layout(layout_id, name, project_id):
    """Save project_id's current widgets as a new named layout."""
    widgets = capture_layout_widgets(project_id)
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO layouts (id, name, widgets, date_created) VALUES (?, ?, ?, ?)""",
            (layout_id, name, json.dumps(widgets), datetime.now(timezone.utc).isoformat()),
        )


def update_layout(layout_id, name=None, project_id=None):
    """Rename a layout, re-capture its widgets from project_id, or both."""
    widgets = capture_layout_widgets(project_id) if project_id is not None else None
    with get_conn() as conn:
        if name is not None:
            conn.execute("UPDATE layouts SET name = ? WHERE id = ?", (name, layout_id))
        if widgets is not None:
            conn.execute(
                "UPDATE layouts SET widgets = ? WHERE id = ?",
                (json.dumps(widgets), layout_id),
            )


def delete_layout(layout_id):
    """Delete a layout. Nothing references it back -- a project that was
    built from this layout keeps its widgets exactly as they are."""
    with get_conn() as conn:
        conn.execute("DELETE FROM layouts WHERE id = ?", (layout_id,))


# --- Project spaces: canvas --------------------------------------------------

# The columns a PATCH may touch. project_id and id are absent on purpose: a node
# can't move between projects or change identity, only what it holds and where
# it sits. app.py filters incoming bodies against this same list, so the two
# can't drift apart.
CANVAS_NODE_PATCH_COLUMNS = (
    "kind", "reference_id", "x", "y", "w", "h", "locked", "content", "config", "z_index",
)

# An edge has exactly one mutable column: source_node_id/target_node_id are
# fixed at creation (reconnecting an edge means deleting and remaking it, not
# patching it), so this exists mainly to keep the same
# app.py-filters-against-this-list pattern CANVAS_NODE_PATCH_COLUMNS uses.
CANVAS_EDGE_PATCH_COLUMNS = ("style",)


def list_canvas_nodes(project_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM canvas_nodes WHERE project_id = ? ORDER BY z_index, id",
            (project_id,),
        ).fetchall()
        return [_canvas_node_to_dict(r) for r in rows]


def list_canvas_edges(project_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM canvas_edges WHERE project_id = ? ORDER BY id", (project_id,)
        ).fetchall()
        return [_canvas_edge_to_dict(r) for r in rows]


def get_canvas_node(node_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM canvas_nodes WHERE id = ?", (node_id,)).fetchone()
        return _canvas_node_to_dict(row) if row else None


def get_canvas_edge(edge_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM canvas_edges WHERE id = ?", (edge_id,)).fetchone()
        return _canvas_edge_to_dict(row) if row else None


def create_canvas_node(node_id, project_id, kind, reference_id=None, x=0.0, y=0.0,
                       w=None, h=None, locked=False, content=None, config=None,
                       z_index=0):
    with get_conn() as conn:
        _insert_canvas_node(
            conn, node_id, project_id, kind, reference_id, x, y, w, h, locked,
            content, config, z_index,
        )


def update_canvas_node(node_id, **fields):
    """Patch whichever of a node's columns were actually sent.

    A partial update, unlike the grid's bulk save, because the canvas persists
    every drag as it happens: a drag sends x and y, and must not overwrite the
    node's content with a stale copy it happened to be holding.
    """
    sets, params = [], []
    for column in CANVAS_NODE_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "locked":
            value = 1 if value else 0
        elif column == "config":
            value = json.dumps(value) if value is not None else None
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE canvas_nodes SET {', '.join(sets)} WHERE id = ?", [*params, node_id]
        )
        if "config" in fields:
            row = conn.execute("SELECT kind FROM canvas_nodes WHERE id = ?", (node_id,)).fetchone()
            if row and row["kind"] == "pages":
                _note_placed_pages(conn, fields["config"])


def delete_canvas_node(node_id):
    """Delete a node and every edge that touched it -- an edge to nothing has
    no meaning, and would be drawn as a line into empty space."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM canvas_edges WHERE source_node_id = ? OR target_node_id = ?",
            (node_id, node_id),
        )
        conn.execute("DELETE FROM canvas_nodes WHERE id = ?", (node_id,))


def create_canvas_edge(edge_id, project_id, source_node_id, target_node_id, style=None):
    with get_conn() as conn:
        _insert_canvas_edge(conn, edge_id, project_id, source_node_id, target_node_id, style)


def update_canvas_edge(edge_id, **fields):
    """Patch whichever of an edge's columns were actually sent -- style only,
    today, but the shape mirrors update_canvas_node's so a future mutable
    column doesn't need a new function."""
    sets, params = [], []
    for column in CANVAS_EDGE_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "style":
            value = json.dumps(value) if value is not None else None
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE canvas_edges SET {', '.join(sets)} WHERE id = ?", [*params, edge_id]
        )


def delete_canvas_edge(edge_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM canvas_edges WHERE id = ?", (edge_id,))


def replace_canvas(project_id, nodes, edges):
    """Swap a project's whole canvas for a new one, in a single transaction.

    The bulk import/export path. Whole-canvas rather than a diff because the
    caller sends the complete state it wants to exist, and a half-applied
    canvas -- nodes replaced but old edges still pointing at gone nodes --
    would be worse than either outcome.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM canvas_edges WHERE project_id = ?", (project_id,))
        conn.execute("DELETE FROM canvas_nodes WHERE project_id = ?", (project_id,))
        for node in nodes:
            _insert_canvas_node(
                conn,
                node["id"],
                project_id,
                node.get("kind"),
                node.get("reference_id"),
                node.get("x", 0.0),
                node.get("y", 0.0),
                node.get("w"),
                node.get("h"),
                node.get("locked"),
                node.get("content"),
                node.get("config"),
                node.get("z_index", 0),
            )
        for edge in edges:
            _insert_canvas_edge(
                conn,
                edge["id"],
                project_id,
                edge.get("source_node_id"),
                edge.get("target_node_id"),
                edge.get("style"),
            )


def _insert_canvas_node(conn, node_id, project_id, kind, reference_id, x, y, w, h,
                        locked, content, config, z_index):
    conn.execute(
        """INSERT INTO canvas_nodes
               (id, project_id, kind, reference_id, x, y, w, h, locked, content,
                config, z_index)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            node_id,
            project_id,
            kind,
            reference_id,
            x,
            y,
            w,
            h,
            1 if locked else 0,
            content,
            json.dumps(config) if config is not None else None,
            z_index or 0,
        ),
    )
    if kind == "pages":
        _note_placed_pages(conn, config)


def _insert_canvas_edge(conn, edge_id, project_id, source_node_id, target_node_id, style):
    conn.execute(
        """INSERT INTO canvas_edges
               (id, project_id, source_node_id, target_node_id, style)
           VALUES (?, ?, ?, ?, ?)""",
        (
            edge_id,
            project_id,
            source_node_id,
            target_node_id,
            json.dumps(style) if style is not None else None,
        ),
    )


def _canvas_node_to_dict(row):
    d = dict(row)
    d["config"] = json.loads(d["config"]) if d["config"] else None
    d["locked"] = bool(d["locked"])
    return d


def _canvas_edge_to_dict(row):
    d = dict(row)
    d["style"] = json.loads(d["style"]) if d["style"] else None
    return d


# --- Portfolio pages ----------------------------------------------------
#
# The staging store behind a spread's pages. See PORTFOLIO_PAGES_SCHEMA, and
# portfolio.py for everything that happens to the files.


def _note_placed_pages(conn, config):
    """Record that the pages a spread's config names have been on a document.

    Done here, on the canvas-node writers, rather than in the routes: a spread
    is written by the canvas's debounced PATCH, the bulk PUT, the management
    view's place/fill and the migration, and the only thing they all share is
    this module. One hook is a guarantee; four route-side calls are a hope.
    """
    entries = config.get("pages") if isinstance(config, dict) else None
    ids = [
        page["page_id"]
        for page in entries or []
        if isinstance(page, dict) and isinstance(page.get("page_id"), str) and page["page_id"]
    ]
    if ids:
        marks = ", ".join("?" for _ in ids)
        conn.execute(
            f"UPDATE portfolio_pages SET ever_placed = 1 WHERE ever_placed = 0 AND id IN ({marks})",
            ids,
        )


def insert_portfolio_page(page_id, project_id, filepath, content_hash, width, height,
                          filename=None, uploaded_at=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO portfolio_pages
                   (id, project_id, filepath, content_hash, width, height, uploaded_at, filename)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                page_id,
                project_id,
                filepath,
                content_hash,
                width,
                height,
                uploaded_at or datetime.now(timezone.utc).isoformat(),
                filename,
            ),
        )


def get_portfolio_page(page_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM portfolio_pages WHERE id = ?", (page_id,)).fetchone()
        return _portfolio_page_to_dict(row) if row else None


def list_portfolio_pages(project_id):
    """Oldest first, which is the order a batch was uploaded in (rowid breaks
    the tie between files that arrived in the same instant)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM portfolio_pages WHERE project_id = ? ORDER BY uploaded_at, rowid",
            (project_id,),
        ).fetchall()
        return [_portfolio_page_to_dict(r) for r in rows]


def find_portfolio_page_by_hash(project_id, content_hash):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM portfolio_pages WHERE project_id = ? AND content_hash = ? "
            "ORDER BY uploaded_at, rowid",
            (project_id, content_hash),
        ).fetchone()
        return _portfolio_page_to_dict(row) if row else None


def delete_portfolio_page(page_id):
    """Remove a staged page, and empty the slot of every spread that used it.

    One transaction, so a spread is never left naming a page that is gone. The
    slot stays -- pagination is the document, and dropping it would quietly
    renumber every page after it (the same rule delete_reference follows for a
    reference on an unmigrated spread). Returns the deleted row so the caller
    can remove its file, or None if there was no such page.
    """
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM portfolio_pages WHERE id = ?", (page_id,)).fetchone()
        if not row:
            return None
        conn.execute("DELETE FROM portfolio_pages WHERE id = ?", (page_id,))
        _empty_spread_pages(conn, "page_id", page_id)
        return _portfolio_page_to_dict(row)


def list_spread_nodes(project_id=None):
    """Every portfolio spread, in canvas order -- of one project, or (for the
    migration, which must reach all of them) of every project."""
    with get_conn() as conn:
        if project_id is None:
            rows = conn.execute(
                "SELECT * FROM canvas_nodes WHERE kind = 'pages' ORDER BY project_id, z_index, id"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM canvas_nodes WHERE kind = 'pages' AND project_id = ? ORDER BY z_index, id",
                (project_id,),
            ).fetchall()
        return [_canvas_node_to_dict(r) for r in rows]


def _portfolio_page_to_dict(row):
    d = dict(row)
    d["ever_placed"] = bool(d["ever_placed"])
    return d


# --- Schedule: deliverables ---------------------------------------------


def create_deliverable(deliverable_id, project_id, title, description=None, due_at=None,
                       weighting=None, spec=None, position=None,
                       brief_id=None, source_key=None):
    with get_conn() as conn:
        if position is None:
            position = _next_position(conn, "deliverables", project_id)
        conn.execute(
            """INSERT INTO deliverables
                   (id, project_id, title, description, due_at, weighting, spec, position,
                    brief_id, source_key)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                deliverable_id,
                project_id,
                title,
                description,
                due_at,
                weighting,
                json.dumps(spec) if spec is not None else None,
                position,
                brief_id,
                source_key,
            ),
        )


def list_deliverables(project_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM deliverables WHERE project_id = ? ORDER BY position, due_at",
            (project_id,),
        ).fetchall()
        return [_deliverable_to_dict(r) for r in rows]


def get_deliverable(deliverable_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM deliverables WHERE id = ?", (deliverable_id,)
        ).fetchone()
        return _deliverable_to_dict(row) if row else None


def get_deliverables_by_ids(ids):
    """Many deliverables at once, across projects -- the scheduler holds tasks
    from every project at the same time, so it can't ask project by project."""
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM deliverables WHERE id IN ({placeholders})", list(ids)
        ).fetchall()
        return [_deliverable_to_dict(r) for r in rows]


DELIVERABLE_PATCH_COLUMNS = ("title", "description", "due_at", "weighting", "spec", "position")


def update_deliverable(deliverable_id, **fields):
    """Patch whichever of a deliverable's columns were actually sent."""
    sets, params = [], []
    for column in DELIVERABLE_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "spec":
            value = json.dumps(value) if value is not None else None
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE deliverables SET {', '.join(sets)} WHERE id = ?", [*params, deliverable_id]
        )


def delete_deliverable(deliverable_id):
    """Delete a deliverable. Its tasks outlive it -- see TASKS_SCHEMA -- so
    their deliverable_id is cleared rather than the tasks being removed."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET deliverable_id = NULL WHERE deliverable_id = ?", (deliverable_id,)
        )
        conn.execute("DELETE FROM deliverables WHERE id = ?", (deliverable_id,))


def list_brief_deliverables(brief_id):
    """Every deliverable a given brief created, in grid order."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM deliverables WHERE brief_id = ? ORDER BY position, due_at",
            (brief_id,),
        ).fetchall()
        return [_deliverable_to_dict(r) for r in rows]


def find_brief_deliverable(brief_id, source_key):
    """The one deliverable this brief created for `source_key`, or None. The
    pair is what a re-import matches an extracted item against."""
    if not (brief_id and source_key):
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM deliverables WHERE brief_id = ? AND source_key = ?",
            (brief_id, source_key),
        ).fetchone()
        return _deliverable_to_dict(row) if row else None


def _deliverable_to_dict(row):
    d = dict(row)
    d["spec"] = json.loads(d["spec"]) if d["spec"] else None
    return d


# --- Schedule: tasks ------------------------------------------------------


def create_task(task_id, title, project_id=None, deliverable_id=None, description=None,
                measurable_goal=None, deadline=None, required_location_id=None,
                support_level="independent", est_minutes=None, importance=None,
                difficulty=None, is_finishing=False, is_domestic=False, status="pending",
                recurrence_id=None, continues_task_id=None,
                est_minutes_source=None, importance_source=None, difficulty_source=None,
                brief_id=None, source_key=None, sequence_position=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO tasks
                   (id, project_id, deliverable_id, title, description, measurable_goal,
                    deadline, required_location_id, support_level, est_minutes, importance,
                    difficulty, is_finishing, is_domestic, status, recurrence_id,
                    continues_task_id, slip_count, est_minutes_source, importance_source,
                    difficulty_source, created_at, brief_id, source_key, sequence_position)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task_id,
                project_id,
                deliverable_id,
                title,
                description,
                measurable_goal,
                deadline,
                required_location_id,
                support_level,
                est_minutes,
                importance,
                difficulty,
                1 if is_finishing else 0,
                1 if is_domestic else 0,
                status,
                recurrence_id,
                continues_task_id,
                est_minutes_source,
                importance_source,
                difficulty_source,
                datetime.now(timezone.utc).isoformat(),
                brief_id,
                source_key,
                sequence_position,
            ),
        )


def get_task(task_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task_to_dict(row) if row else None


def get_tasks_by_ids(ids):
    """Many tasks at once, e.g. to name every task in a rejected dependency
    cycle without a query per task."""
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM tasks WHERE id IN ({placeholders})", ids
        ).fetchall()
        return [_task_to_dict(r) for r in rows]


def list_tasks(project_id=None, deliverable_id=None, status=None, category_id=None):
    """Tasks, optionally narrowed by project, deliverable and/or status -- any
    combination may be given at once (AND). `None` means "don't filter on
    this"; there's no separate way to ask for exactly the unassigned
    (project_id IS NULL) tasks here, since nothing yet needs it.
    """
    clauses, params = [], []
    if project_id is not None:
        clauses.append("project_id = ?")
        params.append(project_id)
    if deliverable_id is not None:
        clauses.append("deliverable_id = ?")
        params.append(deliverable_id)
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if category_id is not None:
        clauses.append("id IN (SELECT task_id FROM task_categories WHERE category_id = ?)")
        params.append(category_id)
    query = "SELECT * FROM tasks"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY created_at DESC"
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [_task_to_dict(r) for r in rows]


def list_tasks_for_recurrence(recurrence_id):
    """Every task ever spawned by one recurrence rule, oldest first -- the
    scheduler reads this to check whether a rule already has an outstanding
    instance (so a missed one never stacks a second) and to find the most
    recent completed instance to template the next one from."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE recurrence_id = ? ORDER BY created_at",
            (recurrence_id,),
        ).fetchall()
        return [_task_to_dict(r) for r in rows]


# The columns a PUT may touch. id and created_at are absent on purpose -- a
# task can't change identity or backdate when it was made, only what it is and
# where it stands. app.py filters incoming bodies against this same list, so
# the two can't drift apart (mirrors CANVAS_NODE_PATCH_COLUMNS).
TASK_PATCH_COLUMNS = (
    "project_id", "deliverable_id", "title", "description", "measurable_goal",
    "deadline", "required_location_id", "support_level", "est_minutes",
    "importance", "difficulty", "is_finishing", "is_domestic", "status", "recurrence_id",
    "continues_task_id", "slip_count", "est_minutes_source", "importance_source",
    "difficulty_source", "sequence_position",
)


def update_task(task_id, **fields):
    """Patch whichever of a task's columns were actually sent."""
    sets, params = [], []
    for column in TASK_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column in ("is_finishing", "is_domestic"):
            value = 1 if value else 0
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", [*params, task_id])


def _delete_task_rows(conn, task_id):
    """The row-level teardown of a task, on a caller-supplied connection so it
    can run inside a larger transaction (see reset_brief)."""
    conn.execute(
        "DELETE FROM task_dependencies WHERE task_id = ? OR depends_on_task_id = ?",
        (task_id, task_id),
    )
    conn.execute("DELETE FROM task_actuals WHERE task_id = ?", (task_id,))
    conn.execute("DELETE FROM task_resources WHERE task_id = ?", (task_id,))
    conn.execute("DELETE FROM task_categories WHERE task_id = ?", (task_id,))
    conn.execute("DELETE FROM scheduled_blocks WHERE task_id = ?", (task_id,))
    conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))


def delete_task(task_id):
    """Delete a task and everything that only exists because of it: its
    dependency edges (both directions -- it may depend on others and have
    others depending on it), its recorded actuals, its resource links, and its
    scheduled blocks.
    Mirrors delete_reference's cleanup of everything pointing at a deleted
    reference."""
    with get_conn() as conn:
        _delete_task_rows(conn, task_id)


def list_brief_tasks(brief_id):
    """Every task a given brief created (skeleton tasks and mandatory-activity
    tasks alike), newest first."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE brief_id = ? ORDER BY created_at DESC", (brief_id,)
        ).fetchall()
        return [_task_to_dict(r) for r in rows]


def find_brief_task_by_source(brief_id, source_key):
    """The task this brief created for `source_key`, or None -- how a re-import
    matches a mandatory activity against what it produced last time."""
    if not (brief_id and source_key):
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE brief_id = ? AND source_key = ?",
            (brief_id, source_key),
        ).fetchone()
        return _task_to_dict(row) if row else None


def _task_to_dict(row):
    d = dict(row)
    d["is_finishing"] = bool(d["is_finishing"])
    d["is_domestic"] = bool(d["is_domestic"])
    # The resources this task is a trip for, inlined so a task card can show
    # its links without a request per card. Writes still go through the
    # /api/tasks/<id>/resources routes -- this is read-only sugar.
    d["resource_ids"] = list_task_resources(d["id"])
    d["categories"] = list_task_categories(d["id"])
    return d


# --- Task categories --------------------------------------------------------


def list_categories():
    """Every category in display order, with how many tasks carry it."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT c.id, c.name, c.colour, c.position, c.auto_key, COUNT(tc.task_id) AS task_count FROM categories c
               LEFT JOIN task_categories tc ON tc.category_id = c.id
               GROUP BY c.id ORDER BY c.position, c.name"""
        ).fetchall()
        return [dict(r) for r in rows]


def get_category(category_id):
    with get_conn() as conn:
        row = conn.execute("SELECT id, name, colour, position, auto_key FROM categories WHERE id = ?", (category_id,)).fetchone()
        return dict(row) if row else None


def create_category(category_id, name, colour=None):
    with get_conn() as conn:
        position = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM categories").fetchone()[0]
        conn.execute(
            "INSERT INTO categories (id, name, colour, position) VALUES (?, ?, ?, ?)",
            (category_id, name, colour, position),
        )


CATEGORY_PATCH_COLUMNS = ("name", "colour", "position")


def update_category(category_id, **fields):
    sets = [f"{c} = ?" for c in CATEGORY_PATCH_COLUMNS if c in fields]
    if not sets:
        return
    params = [fields[c] for c in CATEGORY_PATCH_COLUMNS if c in fields]
    with get_conn() as conn:
        conn.execute(f"UPDATE categories SET {', '.join(sets)} WHERE id = ?", [*params, category_id])


def delete_category(category_id):
    """Remove a category and its links. The tasks themselves are untouched."""
    with get_conn() as conn:
        conn.execute("DELETE FROM task_categories WHERE category_id = ?", (category_id,))
        conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))


def list_task_categories(task_id):
    """A task's categories as [{id, name, colour}], in category display order."""
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT c.id, c.name, c.colour FROM task_categories tc
               JOIN categories c ON c.id = tc.category_id
               WHERE tc.task_id = ? ORDER BY c.position, c.name""",
            (task_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def resolve_category_ids(refs):
    """Turn a list of category ids and/or names into ids. Raises ValueError
    naming any that don't exist, so a typo is a 400 rather than a silent drop."""
    ids, missing = [], []
    with get_conn() as conn:
        for ref in refs or []:
            row = conn.execute(
                "SELECT id FROM categories WHERE id = ? OR name = ? COLLATE NOCASE", (ref, ref)
            ).fetchone()
            if row:
                if row["id"] not in ids:
                    ids.append(row["id"])
            else:
                missing.append(str(ref))
    if missing:
        raise ValueError("unknown categor" + ("y: " if len(missing) == 1 else "ies: ") + ", ".join(missing))
    return ids


def set_task_categories(task_id, category_ids):
    """Replace a task's categories with exactly these (already-resolved) ids."""
    with get_conn() as conn:
        conn.execute("DELETE FROM task_categories WHERE task_id = ?", (task_id,))
        for cid in category_ids:
            conn.execute(
                "INSERT OR IGNORE INTO task_categories (task_id, category_id) VALUES (?, ?)",
                (task_id, cid),
            )


def auto_category_ids(project_id=None, is_domestic=False, from_email=False):
    """The categories a new task gets when it was created without any:
    see CATEGORIES_SCHEMA's auto_key."""
    keys = [k for k, on in (("project", project_id), ("domestic", is_domestic), ("email", from_email)) if on]
    if not keys:
        return []
    placeholders = ",".join("?" for _ in keys)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT id FROM categories WHERE auto_key IN ({placeholders}) ORDER BY position", keys
        ).fetchall()
        return [r["id"] for r in rows]


# --- Schedule: task dependencies -------------------------------------------


def list_task_dependencies(task_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT depends_on_task_id FROM task_dependencies WHERE task_id = ?", (task_id,)
        ).fetchall()
        return [r["depends_on_task_id"] for r in rows]


def list_all_task_dependencies():
    """Every dependency edge in the database at once. The scheduler builds
    the whole graph before it starts, and one query beats one per task."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT task_id, depends_on_task_id FROM task_dependencies"
        ).fetchall()
        return [dict(r) for r in rows]


def list_dependent_task_ids(depends_on_task_id):
    """Every task that depends on `depends_on_task_id` -- the reverse of
    list_task_dependencies. What a partial outcome needs to repoint: if B is
    in this list for A and A goes partial, B's edge has to move from A to the
    remainder (see scheduling.resolve_partial)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT task_id FROM task_dependencies WHERE depends_on_task_id = ?",
            (depends_on_task_id,),
        ).fetchall()
        return [r["task_id"] for r in rows]


def task_dependency_cycle(task_id, depends_on_task_id):
    """The chain of existing dependencies that would close into a cycle if
    task_id were made to depend on depends_on_task_id -- as a list of task ids
    running from depends_on_task_id to task_id -- or None if the new edge is
    safe to add.

    Walks depends_on edges forward from depends_on_task_id, the same direction
    the scheduler will later walk them to order work. If that walk ever
    reaches task_id, task_id already sits somewhere upstream of
    depends_on_task_id, so making task_id depend on it too would close a loop.
    A direct self-dependency (task_id == depends_on_task_id) is caught by the
    same check, since the walk starts at depends_on_task_id.

    Lives here rather than only behind the /dependencies route so the future
    scheduler can run the same check before it relies on the graph being
    acyclic.
    """
    if task_id == depends_on_task_id:
        return [task_id, depends_on_task_id]

    with get_conn() as conn:
        rows = conn.execute(
            "SELECT task_id, depends_on_task_id FROM task_dependencies"
        ).fetchall()
    edges = {}
    for row in rows:
        edges.setdefault(row["task_id"], []).append(row["depends_on_task_id"])

    parents = {depends_on_task_id: None}
    queue = [depends_on_task_id]
    while queue:
        node = queue.pop(0)
        if node == task_id:
            path = []
            while node is not None:
                path.append(node)
                node = parents[node]
            return list(reversed(path))
        for nxt in edges.get(node, ()):
            if nxt not in parents:
                parents[nxt] = node
                queue.append(nxt)
    return None


def add_task_dependency(task_id, depends_on_task_id):
    """Record that task_id depends on depends_on_task_id. Callers must check
    task_dependency_cycle first -- this function trusts the caller and simply
    writes the edge."""
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO task_dependencies (task_id, depends_on_task_id) VALUES (?, ?)",
            (task_id, depends_on_task_id),
        )


def remove_task_dependency(task_id, depends_on_task_id):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM task_dependencies WHERE task_id = ? AND depends_on_task_id = ?",
            (task_id, depends_on_task_id),
        )


# --- Schedule: task actuals -------------------------------------------------


def save_task_actual(task_id, actual_minutes=None, actual_difficulty=None,
                     actual_importance=None, notes=None, completed_at=None):
    """Record (or replace) how a task actually went. One row per task,
    upserted so correcting a mis-recorded actual updates in place rather than
    erroring on the primary key.

    `completed_at` defaults to now, but a caller that already knows when the
    work finished (the scheduler, resolving an outcome against an explicit
    anchor) passes it in -- recurrence cadence is measured from this moment,
    so a test that can't control it can't test a late completion shifting the
    next instance."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO task_actuals
                   (task_id, actual_minutes, actual_difficulty, actual_importance,
                    completed_at, notes)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(task_id) DO UPDATE SET
                   actual_minutes = excluded.actual_minutes,
                   actual_difficulty = excluded.actual_difficulty,
                   actual_importance = excluded.actual_importance,
                   completed_at = excluded.completed_at,
                   notes = excluded.notes""",
            (
                task_id,
                actual_minutes,
                actual_difficulty,
                actual_importance,
                completed_at or datetime.now(timezone.utc).isoformat(),
                notes,
            ),
        )


def get_task_actual(task_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM task_actuals WHERE task_id = ?", (task_id,)).fetchone()
        return dict(row) if row else None


# --- Schedule: idempotent replay of queued phone mutations ------------------
#
# See CLIENT_OPERATIONS_SCHEMA. These two functions are the whole mechanism:
# app.py's `idempotent` decorator asks get_client_operation whether an incoming
# client_id has been seen, replays the stored response if so, and otherwise
# calls save_client_operation once the handler has run and returned a 2xx.


def get_client_operation(client_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM client_operations WHERE client_id = ?", (client_id,)
        ).fetchone()
        return dict(row) if row else None


def save_client_operation(client_id, response_json, status_code):
    """Record that a client-id'd mutation has been applied, with the exact JSON
    it returned. Insert-only (ON CONFLICT DO NOTHING): if two replays of one
    action race, the first to land wins and its stored response is the one
    every later replay gets -- a second write can't move the goalposts."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO client_operations
                   (client_id, response_json, status_code, created_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(client_id) DO NOTHING""",
            (client_id, response_json, status_code,
             datetime.now(timezone.utc).isoformat()),
        )


# --- Schedule: scheduled blocks ----------------------------------------------


def create_scheduled_block(block_id, task_id, start, end, kind="task", is_locked=False,
                           commitment_id=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO scheduled_blocks
                   (id, task_id, commitment_id, start, end, is_locked, kind, generated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                block_id,
                task_id,
                commitment_id,
                start,
                end,
                1 if is_locked else 0,
                kind,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def get_scheduled_block(block_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM scheduled_blocks WHERE id = ?", (block_id,)).fetchone()
        return _scheduled_block_to_dict(row) if row else None


def list_scheduled_blocks_for_task(task_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_blocks WHERE task_id = ? ORDER BY start", (task_id,)
        ).fetchall()
        return [_scheduled_block_to_dict(r) for r in rows]


def list_locked_scheduled_blocks():
    """Every locked task block, in start order -- what a replan has to seed
    back into the walk so a pin survives it (see scheduling.plan). Only
    'task' blocks are ever locked: a travel or break block is derived from
    the placements around it and has nothing of its own to pin."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_blocks WHERE is_locked = 1 AND kind = 'task' "
            "ORDER BY start, id"
        ).fetchall()
        return [_scheduled_block_to_dict(r) for r in rows]


def list_past_task_blocks(before):
    """Every 'task' block that starts before `before` (an ISO moment) --
    candidates for scheduling.resolve_lapsed_blocks to check for a task that
    was never explicitly resolved. Unlocked and locked alike: a lock protects
    a block from being *moved*, not from being asked whether it happened."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_blocks WHERE kind = 'task' AND start < ? ORDER BY start, id",
            (before,),
        ).fetchall()
        return [_scheduled_block_to_dict(r) for r in rows]


def set_scheduled_block_locked(block_id, is_locked):
    with get_conn() as conn:
        conn.execute(
            "UPDATE scheduled_blocks SET is_locked = ? WHERE id = ?",
            (1 if is_locked else 0, block_id),
        )


def move_scheduled_block(block_id, start, end, is_locked=True):
    """Reposition a task block -- dragging it on the calendar -- and lock it
    at the new slot in the same write, since a drag that didn't pin the
    result would just be undone by the next replan. Distinct from
    set_scheduled_block_locked, which only ever flips the flag at the block's
    existing time; this is the one place scheduled_blocks.start/end changes
    outside of a full replan."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE scheduled_blocks SET start = ?, end = ?, is_locked = ? WHERE id = ?",
            (start, end, 1 if is_locked else 0, block_id),
        )


def delete_scheduled_block(block_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM scheduled_blocks WHERE id = ?", (block_id,))


def list_scheduled_blocks_between(range_start, range_end):
    """Blocks starting inside [range_start, range_end), by start.

    A half-open range on the block's start, not the overlap test commitments
    use: a scheduled block belongs to the day it starts on, and a calendar
    asking for a week wants that week's blocks, not one that began the
    Sunday before. Ordered by id within a start so a day's worth of
    day-granularity blocks -- which all share the same date string -- come
    back in the same order every time.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scheduled_blocks WHERE start >= ? AND start < ? ORDER BY start, id",
            (range_start, range_end),
        ).fetchall()
        return [_scheduled_block_to_dict(r) for r in rows]


def replace_scheduled_blocks(blocks, cutoff=None):
    """Replace scheduled blocks with this plan's, in one transaction.

    Wholesale from `cutoff` (an ISO moment) onward, same contract as
    save_working_hours for the window it covers: that part of the table IS
    the current plan, and merging a new plan into the remains of an old one
    would leave blocks for work the new plan placed elsewhere. Each block
    supplies its own id -- the scheduler derives ids from the placement so an
    unmoved block keeps its id across replans (see scheduling._block_id).

    Anything starting before `cutoff` is left alone. plan() never places
    there -- today's already-passed hours are never planned into, and nothing
    earlier is either -- so those rows are history: a completed or partial
    task's record of when it actually happened, or a not-completed block
    resolve_lapsed_blocks hasn't got to yet. Rewriting them wholesale on every
    replan would erase that the moment a plan runs the next day. `cutoff=None`
    keeps the old wholesale-everything behaviour, which is what a caller with
    no notion of "now" (or a test seeding the table directly) wants.
    """
    generated_at = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        if cutoff is None:
            conn.execute("DELETE FROM scheduled_blocks")
        else:
            conn.execute("DELETE FROM scheduled_blocks WHERE start >= ?", (cutoff,))
        conn.executemany(
            """INSERT INTO scheduled_blocks
                   (id, task_id, commitment_id, start, end, is_locked, kind, generated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (
                    b["id"],
                    b.get("task_id"),
                    b.get("commitment_id"),
                    b["start"],
                    b["end"],
                    1 if b.get("is_locked") else 0,
                    b.get("kind", "task"),
                    generated_at,
                )
                for b in blocks
            ],
        )


def _scheduled_block_to_dict(row):
    d = dict(row)
    d["is_locked"] = bool(d["is_locked"])
    return d


# --- Schedule: commitments ---------------------------------------------------


def create_commitment(commitment_id, title, start, end, kind=None, location_id=None,
                      support_level="none", source=None, external_uid=None, energy_cost=None,
                      home_first=False, prep_minutes=None, location_name=None, travel_minutes=None,
                      meta=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO commitments
                   (id, title, start, end, kind, location_id, support_level, source,
                    external_uid, energy_cost, home_first, prep_minutes, location_name,
                    travel_minutes, meta)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                commitment_id,
                title,
                start,
                end,
                kind,
                location_id,
                support_level,
                source,
                external_uid,
                energy_cost,
                1 if home_first else 0,
                prep_minutes,
                location_name,
                travel_minutes,
                json.dumps(meta) if meta is not None else None,
            ),
        )


def list_commitments():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM commitments ORDER BY start").fetchall()
        return [_commitment_to_dict(r) for r in rows]


def commitments_date_range():
    """(earliest start, latest end) across every commitment, as YYYY-MM-DD
    strings, or (None, None) if none are imported yet.

    Commitments carry no project_id (see COMMITMENTS_SCHEMA) -- this is one
    shared calendar, not a per-project one. That's exactly what makes this
    useful as "the project's timetable": briefs.date_context reads it to
    resolve a bare date's year against something real instead of guessing
    from nothing, and every project drawing from the same imported term
    shares the same range.
    """
    with get_conn() as conn:
        row = conn.execute("SELECT MIN(start) AS lo, MAX(end) AS hi FROM commitments").fetchone()
    lo = row["lo"][:10] if row and row["lo"] else None
    hi = row["hi"][:10] if row and row["hi"] else None
    return (lo, hi)


def get_commitment(commitment_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM commitments WHERE id = ?", (commitment_id,)).fetchone()
        return _commitment_to_dict(row) if row else None


def get_commitment_by_external_uid(external_uid):
    """Look up the commitment an ICS sync already imported for this UID (or
    UID#RECURRENCE-ID -- see ics_import.py), so a re-sync updates it in place
    instead of inserting a duplicate."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM commitments WHERE external_uid = ?", (external_uid,)
        ).fetchone()
        return _commitment_to_dict(row) if row else None


def list_commitments_by_source(source):
    """Every commitment previously imported from this feed -- what
    ics_import.sync_feed diffs the freshly-parsed feed against to find
    occurrences that were deleted upstream."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM commitments WHERE source = ?", (source,)
        ).fetchall()
        return [_commitment_to_dict(r) for r in rows]


def list_commitments_between(range_start, range_end):
    """Commitments overlapping [range_start, range_end) at all, including
    ones that only partially overlap -- the standard interval-overlap test,
    not a containment test. Used by scheduling.available_minutes to find
    what's already busy inside a day's working hours."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM commitments WHERE start < ? AND end > ? ORDER BY start",
            (range_end, range_start),
        ).fetchall()
        return [_commitment_to_dict(r) for r in rows]


COMMITMENT_PATCH_COLUMNS = (
    "title", "start", "end", "kind", "location_id", "support_level", "source",
    "external_uid", "energy_cost", "home_first", "prep_minutes", "location_name",
    "travel_minutes", "meta", "capacity_override",
)

# delivery_type values (see ics_import.py's house-format parser) that a session
# carries because a tutor is there and it's optional to the student: it lands on
# the calendar but doesn't reserve any of the user's own working time unless
# they say otherwise (capacity_override). Kept here because _commitment_to_dict
# is the one place it's consumed.
CAPACITY_EXEMPT_DELIVERY_TYPES = frozenset({"Optional Event"})


def update_commitment(commitment_id, **fields):
    sets, params = [], []
    for column in COMMITMENT_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "home_first":
            value = 1 if value else 0
        elif column == "capacity_override":
            value = None if value is None else (1 if value else 0)
        elif column == "meta":
            value = json.dumps(value) if value is not None else None
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE commitments SET {', '.join(sets)} WHERE id = ?", [*params, commitment_id]
        )


def _capacity_exclusion_reason(meta):
    """Why a session wouldn't count against the user's schedule, ignoring any
    manual capacity_override -- so the UI can still say "not your group" on a
    session the user has chosen to keep. None when nothing excludes it."""
    if not meta:
        return None
    if meta.get("mine") is False:
        return "not-your-group"
    if (meta.get("delivery_type") or "") in CAPACITY_EXEMPT_DELIVERY_TYPES:
        return "optional-event"
    return None


def _commitment_to_dict(row):
    d = dict(row)
    d["home_first"] = bool(d["home_first"])
    d["meta"] = json.loads(d["meta"]) if d["meta"] else None
    # Two read-only derived fields the scheduler and the calendar both read
    # instead of re-deriving: whether this session reserves the user's time,
    # and (kept separate, computed before the override) why it might not.
    reason = _capacity_exclusion_reason(d["meta"])
    d["capacity_exclusion_reason"] = reason
    if d["capacity_override"] is not None:
        d["counts_for_capacity"] = bool(d["capacity_override"])
    else:
        d["counts_for_capacity"] = reason is None
    return d


def delete_commitment(commitment_id):
    """Delete a commitment and the home-first prep/travel blocks the scheduler
    inserted for it.

    Those blocks carry commitment_id (see SCHEDULED_BLOCKS_SCHEMA) and mean
    nothing once the commitment is gone -- a "getting ready" block for a
    meeting that no longer exists. A replan would clear them on its own, but
    only from its cutoff forward and only once it runs; deleting them here
    keeps the table referentially clean in the meantime, the same way
    _delete_task_rows clears a task's blocks. They hold no actuals, so unlike
    a completed task's block there is no history to preserve."""
    with get_conn() as conn:
        conn.execute("DELETE FROM scheduled_blocks WHERE commitment_id = ?", (commitment_id,))
        conn.execute("DELETE FROM commitments WHERE id = ?", (commitment_id,))


# --- Schedule: commitment classification cache -----------------------------
#
# Keyed and versioned exactly like colour_analysis (see
# COMMITMENT_CLASSIFICATION_SCHEMA and commitment_classify.py): one row per
# distinct normalised feed-description shape, so a frequent re-sync never
# re-pays the model for a description it has already classified.


def get_commitment_classifications(description_hashes, version):
    """Cached model classifications for these description shapes, as
    {description_hash: fields_dict}. A row at a different algorithm version is
    not a hit -- it's recomputed -- so it's simply left out."""
    if not description_hashes:
        return {}
    placeholders = ",".join("?" for _ in description_hashes)
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT description_hash, fields FROM commitment_classification
                WHERE version = ? AND description_hash IN ({placeholders})""",
            [version, *description_hashes],
        ).fetchall()
        return {r["description_hash"]: json.loads(r["fields"]) for r in rows}


def save_commitment_classification(description_hash, version, fields):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO commitment_classification
                   (description_hash, version, fields, computed_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(description_hash) DO UPDATE SET
                   version = excluded.version,
                   fields = excluded.fields,
                   computed_at = excluded.computed_at""",
            (description_hash, version, json.dumps(fields),
             datetime.now(timezone.utc).isoformat()),
        )


def get_ics_feed_url():
    with get_conn() as conn:
        row = conn.execute("SELECT feed_url FROM ics_feed LIMIT 1").fetchone()
        return row["feed_url"] if row else None


def save_ics_feed_url(feed_url):
    with get_conn() as conn:
        conn.execute("DELETE FROM ics_feed")
        conn.execute("INSERT INTO ics_feed (feed_url) VALUES (?)", (feed_url,))


# --- Schedule: locations ------------------------------------------------------


def create_location(location_id, name, address=None, travel_minutes_from_home=None, notes=None,
                    parent_location_id=None, is_online=False):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO locations
                   (id, name, address, travel_minutes_from_home, notes, parent_location_id,
                    is_online)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (location_id, name, address, travel_minutes_from_home, notes, parent_location_id,
             1 if is_online else 0),
        )


def list_locations():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM locations ORDER BY name").fetchall()
        return [_location_to_dict(r) for r in rows]


def get_location(location_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM locations WHERE id = ?", (location_id,)).fetchone()
        return _location_to_dict(row) if row else None


def _location_to_dict(row):
    d = dict(row)
    d["is_online"] = bool(d["is_online"])
    return d


LOCATION_PATCH_COLUMNS = (
    "name", "address", "travel_minutes_from_home", "notes", "parent_location_id", "is_online",
)


def update_location(location_id, **fields):
    sets, params = [], []
    for column in LOCATION_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "is_online":
            value = 1 if value else 0
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE locations SET {', '.join(sets)} WHERE id = ?", [*params, location_id]
        )


def location_parent_cycle(location_id, new_parent_id):
    """The chain of existing parent links, from new_parent_id up to
    location_id, that would close into a cycle if location_id's
    parent_location_id were set to new_parent_id -- or None if the new link
    is safe.

    A location cannot be its own ancestor. Walks the whole existing chain
    (depth is one level in practice, but this doesn't assume that) rather
    than checking new_parent_id alone, so a deeper setup is still guarded.
    Mirrors task_dependency_cycle's shape: called before the write, which
    trusts the caller and simply writes the column.
    """
    if not new_parent_id:
        return None
    if location_id == new_parent_id:
        return [location_id, new_parent_id]

    with get_conn() as conn:
        rows = conn.execute("SELECT id, parent_location_id FROM locations").fetchall()
    parent_by_id = {r["id"]: r["parent_location_id"] for r in rows}

    chain = [new_parent_id]
    current = new_parent_id
    seen = {new_parent_id}
    while parent_by_id.get(current):
        current = parent_by_id[current]
        chain.append(current)
        if current == location_id:
            return chain
        if current in seen:
            return None  # a pre-existing cycle elsewhere in the data, unrelated to this edge
        seen.add(current)
    return None


def resolve_location_root(location_id):
    """The location at the top of location_id's parent chain -- itself, if it
    has no parent (a child with no parent behaves exactly as before this
    column existed). This is what scheduling.travel_minutes resolves both
    sides to before any travel lookup, so "Studio" and "Library" under the
    same "Harrow Campus" umbrella price as the same place.

    Bounded by `seen` so a cycle that somehow slipped past
    location_parent_cycle can't loop forever -- that function is what
    actually prevents one being written; this just refuses to hang if one
    exists anyway.
    """
    if not location_id:
        return location_id
    with get_conn() as conn:
        rows = conn.execute("SELECT id, parent_location_id FROM locations").fetchall()
    parent_by_id = {r["id"]: r["parent_location_id"] for r in rows}
    current = location_id
    seen = set()
    while parent_by_id.get(current) and current not in seen:
        seen.add(current)
        current = parent_by_id[current]
    return current


def get_locations_by_ids(ids):
    """Many locations at once, e.g. to name every location in a rejected
    parent cycle without a query per location."""
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    with get_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM locations WHERE id IN ({placeholders})", ids
        ).fetchall()
        return [_location_to_dict(r) for r in rows]


def delete_location(location_id):
    """Delete a location and everything that only makes sense pinned to it.

    tasks.required_location_id is cleared rather than the task being removed --
    a location disappearing doesn't mean the work does. Commitments and
    resources that reference this location keep their location_id as it was:
    no cascade for either is specified, so a dangling reference there is no
    worse than an analysis whose reference_ids include a deleted reference
    (see delete_reference).
    """
    with get_conn() as conn:
        conn.execute(
            "UPDATE tasks SET required_location_id = NULL WHERE required_location_id = ?",
            (location_id,),
        )
        conn.execute("DELETE FROM location_hours WHERE location_id = ?", (location_id,))
        conn.execute("DELETE FROM location_overrides WHERE location_id = ?", (location_id,))
        conn.execute(
            "DELETE FROM location_travel WHERE from_location_id = ? OR to_location_id = ?",
            (location_id, location_id),
        )
        conn.execute("DELETE FROM locations WHERE id = ?", (location_id,))


def get_location_hours(location_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM location_hours WHERE location_id = ? ORDER BY weekday", (location_id,)
        ).fetchall()
        return [dict(r) for r in rows]


def save_location_hours(location_id, hours):
    """Replace a location's whole weekly schedule at once. `hours` is a list
    of {weekday, opens, closes} dicts. Wholesale rather than per-day upserts,
    same reasoning as save_widget_layout: the settings UI always submits the
    complete week, and a partial write could leave a stale day sitting under a
    week that otherwise says everything changed.
    """
    with get_conn() as conn:
        conn.execute("DELETE FROM location_hours WHERE location_id = ?", (location_id,))
        conn.executemany(
            "INSERT INTO location_hours (location_id, weekday, opens, closes) VALUES (?, ?, ?, ?)",
            [
                (location_id, h["weekday"], h.get("opens"), h.get("closes"))
                for h in hours
            ],
        )


def list_location_overrides(location_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM location_overrides WHERE location_id = ? ORDER BY date",
            (location_id,),
        ).fetchall()
        return [_location_override_to_dict(r) for r in rows]


def create_location_override(override_id, location_id, date, opens=None, closes=None, closed=False):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO location_overrides (id, location_id, date, opens, closes, closed)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (override_id, location_id, date, opens, closes, 1 if closed else 0),
        )


def delete_location_override(override_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM location_overrides WHERE id = ?", (override_id,))


def _location_override_to_dict(row):
    d = dict(row)
    d["closed"] = bool(d["closed"])
    return d


# --- Schedule: location travel -----------------------------------------------


def list_travel():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM location_travel").fetchall()
        return [dict(r) for r in rows]


def get_travel_minutes(from_location_id, to_location_id):
    """The stored minutes for one ordered pair, or None if no row covers it --
    scheduling.travel_minutes checks both directions before falling back to
    the via-home estimate, so None (not 0) is what lets it tell "no data" from
    "measured at zero minutes"."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT minutes FROM location_travel WHERE from_location_id = ? AND to_location_id = ?",
            (from_location_id, to_location_id),
        ).fetchone()
        return row["minutes"] if row else None


def save_travel(entries):
    """Replace the whole location-to-location travel matrix at once, same
    wholesale-replace reasoning as save_location_hours -- the settings UI
    submits the complete matrix, not one pair at a time."""
    with get_conn() as conn:
        conn.execute("DELETE FROM location_travel")
        conn.executemany(
            """INSERT INTO location_travel (from_location_id, to_location_id, minutes)
               VALUES (?, ?, ?)""",
            [
                (e["from_location_id"], e["to_location_id"], e["minutes"])
                for e in entries
            ],
        )


# --- Schedule: recurrence rules -----------------------------------------------


def create_recurrence_rule(rule_id, interval_days, window_days=1, preferred_time=None, active=True):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO recurrence_rules (id, interval_days, window_days, preferred_time, active)
               VALUES (?, ?, ?, ?, ?)""",
            (rule_id, interval_days, window_days, preferred_time, 1 if active else 0),
        )


def list_recurrence_rules(active_only=False):
    query = "SELECT * FROM recurrence_rules"
    if active_only:
        query += " WHERE active = 1"
    with get_conn() as conn:
        rows = conn.execute(query).fetchall()
        return [_recurrence_rule_to_dict(r) for r in rows]


def get_recurrence_rule(rule_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM recurrence_rules WHERE id = ?", (rule_id,)
        ).fetchone()
        return _recurrence_rule_to_dict(row) if row else None


RECURRENCE_RULE_PATCH_COLUMNS = ("interval_days", "window_days", "preferred_time", "active")


def update_recurrence_rule(rule_id, **fields):
    sets, params = [], []
    for column in RECURRENCE_RULE_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "active":
            value = 1 if value else 0
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE recurrence_rules SET {', '.join(sets)} WHERE id = ?", [*params, rule_id]
        )


def delete_recurrence_rule(rule_id):
    """Delete a rule. Tasks it already spawned keep their recurrence_id as
    written -- same reasoning as analyses keeping old reference_ids -- so a
    deleted rule doesn't retroactively disown the tasks it made."""
    with get_conn() as conn:
        conn.execute("DELETE FROM recurrence_rules WHERE id = ?", (rule_id,))


def _recurrence_rule_to_dict(row):
    d = dict(row)
    d["active"] = bool(d["active"])
    return d


# --- Schedule: resources ------------------------------------------------------


def create_resource(resource_id, name, location_id=None, url=None, notes=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO resources (id, name, location_id, url, notes, date_added)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (resource_id, name, location_id, url, notes, datetime.now(timezone.utc).isoformat()),
        )


def _resource_row_to_dict(row):
    """A resource plus the two things every view of it wants: its place's name
    (from the JOIN in _RESOURCE_SELECT, so the UI needn't cross-reference
    locations) and its stock, inline."""
    d = dict(row)
    d["items"] = list_resource_items(d["id"])
    return d


_RESOURCE_SELECT = """
    SELECT r.*, l.name AS location_name
    FROM resources r
    LEFT JOIN locations l ON l.id = r.location_id
"""


def list_resources():
    with get_conn() as conn:
        rows = conn.execute(
            _RESOURCE_SELECT + " ORDER BY r.date_added DESC"
        ).fetchall()
        return [_resource_row_to_dict(r) for r in rows]


def get_resource(resource_id):
    with get_conn() as conn:
        row = conn.execute(
            _RESOURCE_SELECT + " WHERE r.id = ?", (resource_id,)
        ).fetchone()
        return _resource_row_to_dict(row) if row else None


RESOURCE_PATCH_COLUMNS = ("name", "location_id", "url", "notes")


def update_resource(resource_id, **fields):
    sets, params = [], []
    for column in RESOURCE_PATCH_COLUMNS:
        if column not in fields:
            continue
        sets.append(f"{column} = ?")
        params.append(fields[column])
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE resources SET {', '.join(sets)} WHERE id = ?", [*params, resource_id]
        )


def delete_resource(resource_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM resource_items WHERE resource_id = ?", (resource_id,))
        conn.execute("DELETE FROM task_resources WHERE resource_id = ?", (resource_id,))
        conn.execute("DELETE FROM resources WHERE id = ?", (resource_id,))


def list_resource_items(resource_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM resource_items WHERE resource_id = ?", (resource_id,)
        ).fetchall()
        return [_resource_item_to_dict(r) for r in rows]


def add_resource_item(resource_id, item, tags=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO resource_items (resource_id, item, tags) VALUES (?, ?, ?)
               ON CONFLICT(resource_id, item) DO UPDATE SET tags = excluded.tags""",
            (resource_id, item, json.dumps(tags) if tags is not None else None),
        )


def remove_resource_item(resource_id, item):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM resource_items WHERE resource_id = ? AND item = ?", (resource_id, item)
        )


def _resource_item_to_dict(row):
    d = dict(row)
    d["tags"] = json.loads(d["tags"]) if d["tags"] else []
    return d


def search_resource_items(query):
    """One box over the whole library -- "who sells horsehair canvas". Matches
    a resource's name or notes, or any of its items' text or tags, all
    case-insensitively. Each matching resource comes back once, in the same
    shape as list_resources, with `matched_items` naming the items whose text
    or tags matched (empty when only the name/notes matched)."""
    query = (query or "").strip()
    if not query:
        return []
    like = f"%{query.lower()}%"
    with get_conn() as conn:
        rows = conn.execute(
            _RESOURCE_SELECT
            + """ WHERE lower(r.name) LIKE ?
                     OR lower(coalesce(r.notes, '')) LIKE ?
                     OR EXISTS (
                         SELECT 1 FROM resource_items ri
                         WHERE ri.resource_id = r.id
                           AND (lower(ri.item) LIKE ? OR lower(coalesce(ri.tags, '')) LIKE ?)
                     )
                  ORDER BY r.date_added DESC""",
            (like, like, like, like),
        ).fetchall()
        results = []
        for row in rows:
            d = _resource_row_to_dict(row)
            d["matched_items"] = [
                it
                for it in d["items"]
                if query.lower() in it["item"].lower()
                or any(query.lower() in tag.lower() for tag in it["tags"])
            ]
            results.append(d)
        return results


# --- Schedule: task <-> resource links ---------------------------------------
#
# A plain edge table like task_dependencies: a shop trip can be for several
# resources, and a resource feeds many tasks. Linking also fills the task's
# location if it has none -- a trip to a shop happens at that shop.


def list_task_resources(task_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT resource_id FROM task_resources WHERE task_id = ?", (task_id,)
        ).fetchall()
        return [r["resource_id"] for r in rows]


def list_resources_for_task(task_id):
    """The linked resources as full dicts, newest link-target first -- what the
    task card and the calendar detail panel render."""
    with get_conn() as conn:
        rows = conn.execute(
            _RESOURCE_SELECT
            + """ JOIN task_resources tr ON tr.resource_id = r.id
                  WHERE tr.task_id = ?
                  ORDER BY r.date_added DESC""",
            (task_id,),
        ).fetchall()
        return [_resource_row_to_dict(r) for r in rows]


def add_task_resource(task_id, resource_id):
    """Link a resource to a task. If the task has no required location yet and
    the resource has one, the task inherits it -- a visible write the user can
    override on the task afterwards, not a scheduler special case."""
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO task_resources (task_id, resource_id) VALUES (?, ?)",
            (task_id, resource_id),
        )
        conn.execute(
            """UPDATE tasks
                  SET required_location_id = (
                      SELECT location_id FROM resources WHERE id = :rid
                  )
                WHERE id = :tid
                  AND required_location_id IS NULL
                  AND (SELECT location_id FROM resources WHERE id = :rid) IS NOT NULL""",
            {"rid": resource_id, "tid": task_id},
        )


def remove_task_resource(task_id, resource_id):
    """Unlink only -- a location the task inherited on link stays put, the same
    way removing a reference from a folder leaves the reference alone."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM task_resources WHERE task_id = ? AND resource_id = ?",
            (task_id, resource_id),
        )


# --- Schedule: briefs ----------------------------------------------------------


def create_brief(brief_id, project_id, filepath=None, extracted=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO briefs (id, project_id, filepath, extracted, imported_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                brief_id,
                project_id,
                filepath,
                json.dumps(extracted) if extracted is not None else None,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def list_briefs(project_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM briefs WHERE project_id = ? ORDER BY imported_at DESC", (project_id,)
        ).fetchall()
        return [_brief_to_dict(r) for r in rows]


def get_brief(brief_id):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM briefs WHERE id = ?", (brief_id,)).fetchone()
        return _brief_to_dict(row) if row else None


BRIEF_PATCH_COLUMNS = ("filepath", "extracted")


def update_brief(brief_id, **fields):
    """Patch whichever of a brief's columns were sent -- used to write the
    `applied` summary back into `extracted` once its review sheet is approved."""
    sets, params = [], []
    for column in BRIEF_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "extracted":
            value = json.dumps(value) if value is not None else None
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE briefs SET {', '.join(sets)} WHERE id = ?", [*params, brief_id]
        )


def touch_brief(brief_id):
    """Bump imported_at to now -- a reissued brief was imported again today,
    and the Deliverables banner shows that date."""
    with get_conn() as conn:
        conn.execute(
            "UPDATE briefs SET imported_at = ? WHERE id = ?",
            (datetime.now(timezone.utc).isoformat(), brief_id),
        )


def delete_brief(brief_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM briefs WHERE id = ?", (brief_id,))


# A brief-created task counts as "worked" -- no longer just an import artefact
# -- once it has been finished, partly finished, or has a recorded actual. Its
# actuals are also the estimator's training data (estimation.py), which is the
# expensive thing to lose, so this errs towards keeping.
_WORKED_TASK_STATUSES = ("done", "partial")


def reset_brief(brief_id, purge=False):
    """Undo what a brief's /apply created: its deliverables and tasks.

    Default (purge=False) PRESERVES WORK. A brief-created task that has been
    worked (see _WORKED_TASK_STATUSES, or any task_actuals row) is kept; only
    untouched ones are deleted. Deliverables are always removed -- they carry
    no work record -- and a kept task whose deliverable goes has its
    deliverable_id nulled, the same cascade delete_deliverable defines.

    purge=True removes every brief-created deliverable and task regardless.
    That is the destructive choice and callers must ask for it explicitly.

    Returns {"deleted": {table: n, ...}, "kept_tasks": n, "purged": bool},
    counts per table like reset_schedule. Does not touch the brief row or its
    PDF -- delete_brief and the route own that. Nor Chroma: the task-vector
    collection is rebuilt wholesale from the tasks table on the next estimate
    (estimation.index_task_collection), so a deleted task falls out on its own.
    """
    deleted = {"tasks": 0, "deliverables": 0}
    kept_tasks = 0
    with get_conn() as conn:
        task_rows = conn.execute(
            "SELECT id, status FROM tasks WHERE brief_id = ?", (brief_id,)
        ).fetchall()
        deliverable_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM deliverables WHERE brief_id = ?", (brief_id,)
            ).fetchall()
        ]

        for t in task_rows:
            worked = t["status"] in _WORKED_TASK_STATUSES or conn.execute(
                "SELECT 1 FROM task_actuals WHERE task_id = ?", (t["id"],)
            ).fetchone() is not None
            if worked and not purge:
                kept_tasks += 1
                continue
            _delete_task_rows(conn, t["id"])
            deleted["tasks"] += 1

        for did in deliverable_ids:
            conn.execute(
                "UPDATE tasks SET deliverable_id = NULL WHERE deliverable_id = ?", (did,)
            )
            conn.execute("DELETE FROM deliverables WHERE id = ?", (did,))
            deleted["deliverables"] += 1

    return {"deleted": deleted, "kept_tasks": kept_tasks, "purged": purge}


def _brief_to_dict(row):
    d = dict(row)
    d["extracted"] = json.loads(d["extracted"]) if d["extracted"] else None
    return d


# --- Schedule: supporting documents -----------------------------------------


def create_supporting_document(doc_id, project_id, filename=None, extracted=None):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO supporting_documents (id, project_id, filename, extracted, imported_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                doc_id,
                project_id,
                filename,
                json.dumps(extracted) if extracted is not None else None,
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def list_supporting_documents(project_id):
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM supporting_documents WHERE project_id = ? ORDER BY imported_at DESC",
            (project_id,),
        ).fetchall()
        return [_supporting_document_to_dict(r) for r in rows]


def get_supporting_document(doc_id):
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM supporting_documents WHERE id = ?", (doc_id,)
        ).fetchone()
        return _supporting_document_to_dict(row) if row else None


SUPPORTING_DOCUMENT_PATCH_COLUMNS = ("filename", "extracted")


def update_supporting_document(doc_id, **fields):
    """Patch whichever of a supporting document's columns were sent -- used to
    write the `applied` summary back into `extracted` once its review sheet is
    approved, same as update_brief."""
    sets, params = [], []
    for column in SUPPORTING_DOCUMENT_PATCH_COLUMNS:
        if column not in fields:
            continue
        value = fields[column]
        if column == "extracted":
            value = json.dumps(value) if value is not None else None
        sets.append(f"{column} = ?")
        params.append(value)
    if not sets:
        return
    with get_conn() as conn:
        conn.execute(
            f"UPDATE supporting_documents SET {', '.join(sets)} WHERE id = ?",
            [*params, doc_id],
        )


def delete_supporting_document(doc_id):
    """Delete the document row. Unlike delete_brief/reset_brief, nothing here
    undoes what an /apply already created -- see SUPPORTING_DOCUMENTS_SCHEMA:
    a supporting document isn't re-imported as a diff, so there's no
    provenance trail on its created tasks to walk back through."""
    with get_conn() as conn:
        conn.execute("DELETE FROM supporting_documents WHERE id = ?", (doc_id,))


def _supporting_document_to_dict(row):
    d = dict(row)
    d["extracted"] = json.loads(d["extracted"]) if d["extracted"] else None
    return d


# --- Schedule: working hours ------------------------------------------------


def get_working_hours():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM working_hours ORDER BY weekday").fetchall()
        return [dict(r) for r in rows]


def save_working_hours(hours):
    """Replace the whole weekly working-hours template at once -- same
    wholesale-replace reasoning as save_location_hours."""
    with get_conn() as conn:
        conn.execute("DELETE FROM working_hours")
        conn.executemany(
            "INSERT INTO working_hours (weekday, opens, closes) VALUES (?, ?, ?)",
            [(h["weekday"], h.get("opens"), h.get("closes")) for h in hours],
        )


# --- Schedule: domestic hours -------------------------------------------------


def get_domestic_hours():
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM domestic_hours ORDER BY weekday").fetchall()
        return [dict(r) for r in rows]


def save_domestic_hours(hours):
    """Replace the whole weekly domestic-hours template at once -- same
    wholesale-replace reasoning as save_working_hours, and independent of it:
    the two bands are resized separately."""
    with get_conn() as conn:
        conn.execute("DELETE FROM domestic_hours")
        conn.executemany(
            "INSERT INTO domestic_hours (weekday, opens, closes) VALUES (?, ?, ?)",
            [(h["weekday"], h.get("opens"), h.get("closes")) for h in hours],
        )


# --- Schedule: hours overrides -------------------------------------------------


def list_hours_overrides(band=None):
    """Every per-date resize on file, optionally narrowed to one band --
    scheduling._band_window filters by date itself (see
    location_open_intervals for why: matching the existing per-lookup
    convention rather than adding a second, date-keyed query path)."""
    with get_conn() as conn:
        if band is not None:
            rows = conn.execute(
                "SELECT * FROM hours_overrides WHERE band = ? ORDER BY date", (band,)
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM hours_overrides ORDER BY date").fetchall()
        return [_hours_override_to_dict(r) for r in rows]


def create_hours_override(override_id, date, band, opens=None, closes=None, off=False):
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO hours_overrides (id, date, band, opens, closes, off)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (override_id, date, band, opens, closes, 1 if off else 0),
        )


def delete_hours_override(override_id):
    with get_conn() as conn:
        conn.execute("DELETE FROM hours_overrides WHERE id = ?", (override_id,))


def _hours_override_to_dict(row):
    d = dict(row)
    d["off"] = bool(d["off"])
    return d


# --- Schedule: daily capacity ---------------------------------------------------


def get_daily_capacity(date):
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM daily_capacity WHERE date = ?", (date,)).fetchone()
        return dict(row) if row else None


def save_daily_capacity(date, inferred_energy=None, manual_energy=None, available_minutes=None):
    """Set (or replace) one day's capacity. Upserted on date, since inferring
    energy from actuals and a manual override both write the same row rather
    than owning separate ones."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO daily_capacity (date, inferred_energy, manual_energy, available_minutes)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(date) DO UPDATE SET
                   inferred_energy = excluded.inferred_energy,
                   manual_energy = excluded.manual_energy,
                   available_minutes = excluded.available_minutes""",
            (date, inferred_energy, manual_energy, available_minutes),
        )


# --- Schedule: schedule-wide settings (sleep target, morning routine, bedtime) -------


def get_schedule_settings():
    """Sensible defaults when no row exists yet -- same "absence is the
    default case" convention as working_hours, just for scalars instead of a
    weekly pattern."""
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM schedule_settings LIMIT 1").fetchone()
        if not row:
            return {
                "sleep_target_minutes": DEFAULT_SLEEP_TARGET_MINUTES,
                "morning_routine_minutes": DEFAULT_MORNING_ROUTINE_MINUTES,
                "bedtime_notifications_enabled": False,
                "default_location_umbrella_id": None,
                "cohort_group": None,
                "month_view": DEFAULT_MONTH_VIEW,
            }
        d = dict(row)
        d["bedtime_notifications_enabled"] = bool(d["bedtime_notifications_enabled"])
        # A row written before the column existed has NULL here; the default is
        # the plan, which is the drawing that answers the analytical question.
        d["month_view"] = d["month_view"] or DEFAULT_MONTH_VIEW
        return d


def save_schedule_settings(sleep_target_minutes, morning_routine_minutes,
                           bedtime_notifications_enabled, default_location_umbrella_id=None,
                           cohort_group=None, month_view=None):
    with get_conn() as conn:
        conn.execute("DELETE FROM schedule_settings")
        conn.execute(
            """INSERT INTO schedule_settings
                   (sleep_target_minutes, morning_routine_minutes, bedtime_notifications_enabled,
                    default_location_umbrella_id, cohort_group, month_view)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (sleep_target_minutes, morning_routine_minutes, 1 if bedtime_notifications_enabled else 0,
             default_location_umbrella_id, cohort_group or None,
             month_view if month_view in MONTH_VIEWS else DEFAULT_MONTH_VIEW),
        )


# --- Schedule: reset (clearing test data) -----------------------------------
#
# One place that says what "the schedule" is, shared by the route
# (POST /api/schedule/reset) and any later caller. Anything NOT named in these
# tuples is out of scope for a reset: the reference archive's own tables (which
# only share this SQLite file by accident of being local-first), and
# ics_feed / schedule_settings, which are remembered preferences rather than
# anything a test run produced.

# Task and plan data -- everything that accumulates from actually using the
# scheduler, and the whole reason a reset exists. Always cleared. Ordered
# children before parents for tidiness only; nothing here enforces foreign
# keys, so the order isn't load-bearing.
SCHEDULE_DATA_TABLES = (
    "scheduled_blocks",
    "task_actuals",
    "task_dependencies",
    "task_resources",
    "tasks",
    "commitments",
    "deliverables",
    "recurrence_rules",
    "daily_capacity",
    "hours_overrides",
    # The phone-queue idempotency ledger: keyed on client ids for tasks that a
    # reset has just deleted, so it is only ever noise afterwards.
    "client_operations",
)

# Configuration the user enters once and rarely wants gone -- each group is
# opt-in so "clear the test data" doesn't also wipe an afternoon of setup.
SCHEDULE_LOCATION_TABLES = (
    "location_hours",
    "location_overrides",
    "location_travel",
    "locations",
)
SCHEDULE_HOURS_TABLES = ("working_hours", "domestic_hours")
SCHEDULE_RESOURCE_TABLES = ("resource_items", "resources", "briefs")


def reset_schedule(clear_locations=False, clear_hours=False, clear_resources=False):
    """Empty the schedule back to nothing, for clearing test data between runs.

    Always clears SCHEDULE_DATA_TABLES. Each flag adds one optional group
    (SCHEDULE_LOCATION_TABLES / SCHEDULE_HOURS_TABLES / SCHEDULE_RESOURCE_TABLES)
    -- off by default because that data is configuration, not test noise.

    Runs as one transaction: either every listed table is cleared or none is.
    Returns {table: rows_deleted} in the order the tables were cleared.

    Does NOT touch the task embedding collection -- db.py carries no Chroma
    dependency and isn't about to grow one. A caller that clears tasks must
    also clear embeddings.get_task_collection(), or estimation.py keeps
    offering neighbours from tasks that no longer exist. The one caller, the
    /api/schedule/reset route, does exactly that.
    """
    tables = list(SCHEDULE_DATA_TABLES)
    if clear_locations:
        tables += SCHEDULE_LOCATION_TABLES
    if clear_hours:
        tables += SCHEDULE_HOURS_TABLES
    if clear_resources:
        tables += SCHEDULE_RESOURCE_TABLES

    deleted = {}
    with get_conn() as conn:
        for table in tables:
            # Every name here is a literal from the tuples above, never
            # anything off the wire, so interpolating it is safe -- same as
            # _next_position.
            count = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            conn.execute(f"DELETE FROM {table}")
            deleted[table] = count
    return deleted

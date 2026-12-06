"""kbutillib.interfaces.cli — full KBUtilLib developer CLI.

This package contains all original CLI commands (moved from kbutillib.cli)
plus the WP6 capability-registry adapters.

Sub-modules
-----------
capabilities
    ``kbu cap list/info/run`` — capability registry introspection commands.
scaffold
    ``kbu new-capability`` — stub generator for new @capability-decorated methods.
"""

from __future__ import annotations

import click

# Original CLI commands (moved from kbutillib.cli by WP17)
from .beril import beril_cmd
from .bootstrap import bootstrap_command
from .buildplan import buildplan_cmd

# WP6: capability registry introspection + scaffolder
from .arc import arc_cmd
from .capabilities import cap_cmd
from .clearinghouse import clearinghouse_cmd
from .council import council_cmd
from .dataset import dataset_cmd
from .harness import harness_cmd
from .init import doctor_command, init_command
from .init_notebook import init_notebook_cmd
from .jobdaemon import jobdaemon_cmd
from .jobs import jobs_cmd
from .kbdl_index import kbdl_index_cmd
from ._aliases import AliasedGroup
from .kind import kind_cmd
from .migrate import migrate_cmd
from .model import model_cmd
from .new_project import new_project_command
from .ontomap import ontomap_cmd
from .scaffold import new_capability_cmd
from .session import session_cmd
from .set_cmd import set_cmd
from .subproject import subproject_cmd
from .token import token_cmd
from .update import update_command
from .verab import verab_cmd


# Retired command names that still resolve, so callers pinned to the old
# spelling keep working. Aliases are NOT in ``commands``, so they never appear
# in ``--help`` -- the new name is the only one advertised.
_COMMAND_ALIASES = {"king": "kind"}


class _AliasedGroup(AliasedGroup):
    """Top-level ``kbu`` group; resolves the retired names above."""

    aliases = _COMMAND_ALIASES


@click.group(cls=_AliasedGroup)
@click.version_option()
def main() -> None:
    """kbu -- KBUtilLib developer CLI."""
    # Mint the ONE run_uid for this CLI process here, in the entry point, so
    # every analysis a single invocation performs shares it and any subprocess
    # inherits it via the environment (one CLI process invocation is one run).
    from .model_recording import mint_run_uid

    mint_run_uid()


main.add_command(arc_cmd, name="arc")
main.add_command(beril_cmd, name="beril")
main.add_command(harness_cmd, name="harness")
main.add_command(bootstrap_command, name="bootstrap")
main.add_command(buildplan_cmd, name="buildplan")
main.add_command(clearinghouse_cmd, name="clearinghouse")
main.add_command(council_cmd, name="council")
main.add_command(dataset_cmd, name="dataset")
main.add_command(doctor_command, name="doctor")
main.add_command(init_command, name="init")
main.add_command(init_notebook_cmd, name="init-notebook")
main.add_command(jobs_cmd, name="jobs")
main.add_command(jobdaemon_cmd, name="jobdaemon")
main.add_command(kbdl_index_cmd, name="kbdl-index")
main.add_command(kind_cmd, name="kind")
main.add_command(migrate_cmd, name="migrate")
main.add_command(model_cmd, name="model")
main.add_command(new_project_command, name="new-project")
main.add_command(ontomap_cmd, name="ontomap")
main.add_command(session_cmd, name="session")
main.add_command(set_cmd, name="set")
main.add_command(subproject_cmd, name="subproject")
main.add_command(token_cmd, name="token")
main.add_command(update_command, name="update")
# WP6: capability registry introspection + scaffolder
main.add_command(cap_cmd, name="cap")
main.add_command(new_capability_cmd, name="new-capability")

main.add_command(verab_cmd, name="verab")

"""The ``ros2 grapl`` command group."""

from ros2cli.command import CommandExtension


class GraplCommand(CommandExtension):
    """Whole-graph NoDL tools: observe, describe, conform, diff, validate, generate, serve."""

    def add_arguments(self, parser, cli_name, *, argv=None):
        from grapl.cli import build_parser

        self._parser = parser
        build_parser(parser)

    def main(self, *, parser, args):
        from grapl.cli import run

        return run(args, self._parser)

from django.core.management.base import BaseCommand, CommandError

from events.ai_suggestions import ai_runtime_status


class Command(BaseCommand):
    help = "Verify Groq AI suggestion configuration and optional API readiness."

    def add_arguments(self, parser):
        parser.add_argument(
            "--probe",
            action="store_true",
            help="Verify the configured model against the Groq models endpoint.",
        )

    def handle(self, *args, **options):
        status = ai_runtime_status(probe=options["probe"])
        if not status["ready"]:
            self.stderr.write(
                f"AI_READINESS=unavailable model={status['model']} "
                f"reason={status['error']}"
            )
            raise CommandError(status["error"])

        self.stdout.write(
            f"AI_READINESS=ready configured={status['configured']} "
            f"model={status['model']} endpoint={status['endpoint']}"
        )

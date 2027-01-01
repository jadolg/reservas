from django.db import migrations


class Migration(migrations.Migration):
    # Separate from copying the rooms: PostgreSQL cannot alter a table that has
    # been written to in the same transaction.

    dependencies = [
        ("booking", "0006_special_day_rooms"),
    ]

    operations = [
        migrations.RemoveField(model_name="specialday", name="room"),
    ]

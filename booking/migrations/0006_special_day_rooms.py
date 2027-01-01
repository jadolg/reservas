from django.db import migrations, models


def copy_room(apps, schema_editor):
    for day in apps.get_model("booking", "SpecialDay").objects.exclude(room=None):
        day.rooms.add(day.room_id)


class Migration(migrations.Migration):

    dependencies = [
        ("booking", "0005_removed"),
    ]

    operations = [
        migrations.AddField(
            model_name="specialday",
            name="rooms",
            field=models.ManyToManyField(
                blank=True, to="booking.room", verbose_name="rooms"
            ),
        ),
        migrations.RunPython(copy_room, migrations.RunPython.noop),
    ]

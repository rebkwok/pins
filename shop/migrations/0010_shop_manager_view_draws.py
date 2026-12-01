from django.db import migrations


def view_draw(apps):
    return apps.get_model("auth", "Permission").objects.filter(
        content_type__app_label="shop", codename="view_draw"
    )


def shop_manager(apps):
    return apps.get_model("auth", "Group").objects.filter(name="Shop manager").first()


def add_view_draw(apps, schema_editor):
    """Shop managers can see draws (Draw activity: the numbers and buyers)"""
    group = shop_manager(apps)
    if group is not None:
        group.permissions.add(*view_draw(apps))


def remove_view_draw(apps, schema_editor):
    group = shop_manager(apps)
    if group is not None:
        group.permissions.remove(*view_draw(apps))


class Migration(migrations.Migration):
    dependencies = [
        ("shop", "0009_draws"),
    ]

    operations = [
        migrations.RunPython(add_view_draw, remove_view_draw),
    ]

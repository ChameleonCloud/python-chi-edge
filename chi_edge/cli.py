# Copyright 2021 University of Chicago
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import contextlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID
from typing import Any

import click
import openstack
import yaml
from keystoneauth1 import adapter
from keystoneauth1 import exceptions as ksa_exc
from rich import box
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from chi_edge import LOCAL_EGRESS, SUPPORTED_MACHINE_NAMES, utils
from chi_edge.image import find_boot_partition_id, read_config_json, write_config_json

console = Console()


class BaseCommand(click.Command):
    """A base command class that handles global option parsing."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.params.append(
            click.Option(
                ("--debug/--no-debug",), default=False, help="enable debug logging"
            )
        )

    def invoke(self, ctx: "click.Context") -> "Any":
        debug = ctx.params.pop("debug")
        logging.basicConfig(level=logging.DEBUG if debug else logging.WARNING)
        return super().invoke(ctx)


@click.group()
@click.option(
    "--os-cloud", envvar="OS_CLOUD", default=None, help="clouds.yaml cloud name"
)
@click.pass_context
def cli(ctx, os_cloud):
    """Tools for interacting with the CHI@Edge testbed.

    See the list of subcommands for futher details about device enrollment or other
    capabilities provided by the SDK.
    """
    ctx.ensure_object(dict)
    ctx.obj["os_cloud"] = os_cloud


@cli.group("device", short_help="manage or register devices")
def device():
    pass


@device.command(cls=BaseCommand, short_help="register a new device")
@click.argument("device_name")
@click.option(
    "--machine-name",
    required=True,
    type=click.Choice(SUPPORTED_MACHINE_NAMES.keys()),
    help="type of device",
)
@click.option(
    "--contact-email",
    required=True,
    metavar="EMAIL",
    help="a contact email for the owner of the device",
)
@click.option(
    "--application-credential-id",
    default=None,
    metavar="ID",
    help="an ID of an application credential. If not provided, one will be created automatically.",
)
@click.option(
    "--application-credential-secret",
    default=None,
    metavar="SECRET",
    help="the secret component of the application credential.",
)
@click.option(
    "--device-profile",
    "device_profiles",
    multiple=True,
    metavar="PROFILE",
    help="Device profile for an attached peripheral. Repeat for multiple.",
)
def register(
    device_name: "str",
    machine_name: "str" = None,
    contact_email: "str" = None,
    application_credential_id: "str" = None,
    application_credential_secret: "str" = None,
    device_profiles: "tuple[str, ...]" = (),
):
    """Register a device on the CHI@Edge testbed as DEVICE_NAME.

    This is the first step to enrolling an edge device into the testbed and will result
    in a configuration record for your device being added to the testbed registry. The
    testbed will generate per-device configuration as a result of this registration,
    which you can then use to "bake" a generic base OS image for your target device
    (see: bake command.)

    As a result of registration, your device will be issued a UUID, which you can use
    to interact with the testbed via other SDK methods.

    When you register a device, it will be issued an openstack application credential, this
    delegates *your* access to the device, allowing it to fetch device specific config and
    update information about its status.

    If you need to customize this process, you can generate a credential manually, and pass
    it via --application-credential-id and --application-credential-secret.

    \b
    Supported devices
    -----------------

    Currently a limited number of machine names (types/classes of devices) are supported:

    \b
      raspberrypi3-64: Raspberry Pi 3
      raspberrypi4-64: Raspberry Pi 4
      raspberrypi5: Raspberry Pi 5
      jetson-nano: Nvidia Jetson Nano Devkit
      jetson-xavier-nx-emmc: Nvidia Jetson Xavier NX Devkit
      jetson-orin-nano-devkit-nvme: Nvidia Jetson Orin Nano Devkit
      jetson-agx-orin-devkit: Nvidia Jetson AGX Orin Devkit 32GB
      jetson-agx-orin-devkit-64gb: Nvidia Jetson AGX Orin Devkit 64GB

    \b
    Naming your device
    ------------------

    Every device registered on the testbed requires a machine-friendly name. This must
    be unique on the testbed; for help choosing a name with maximum utility, please
    refer to the enrollment documentation:
    https://chameleoncloud.gitbook.io/chi-edge/device-enrollment/edge-sdk

    """
    with doni_error_handler("failed to register device"):
        if not utils.validate_rfc1123_name(device_name):
            raise click.ClickException("device name must match RFC1123 DNS")

        ctx = click.get_current_context()
        conn = openstack.connect(cloud=ctx.obj.get("os_cloud"))

        if bool(application_credential_id) != bool(application_credential_secret):
            raise click.ClickException(
                "--application-credential-id and --application-credential-secret must be provided together"
            )

        if not application_credential_id:
            cred_name = f"chi-edge-{device_name}"
            for existing in conn.identity.application_credentials(conn.current_user_id):
                if existing.name == cred_name:
                    click.confirm(
                        f"Application credential '{cred_name}' already exists. Delete and recreate it?",
                        abort=True,
                    )
                    conn.identity.delete_application_credential(
                        conn.current_user_id, existing.id
                    )
                    break
            app_cred = conn.identity.create_application_credential(
                conn.current_user_id,
                name=cred_name,
            )
            application_credential_id = app_cred.id
            application_credential_secret = app_cred.secret
            console.print(f"Created application credential [bold]{app_cred.id}[/bold]")

        properties = {
            "application_credential_id": application_credential_id,
            "application_credential_secret": application_credential_secret,
            "contact_email": contact_email,
            "machine_name": machine_name,
        }
        if device_profiles:
            properties["device_profiles"] = list(device_profiles)

        device = (
            doni_client(conn)
            .post(
                "/v1/hardware/",
                json={
                    "name": device_name,
                    "hardware_type": "device.balena",
                    "properties": properties,
                },
            )
            .json()
        )
        print_device(device)


@device.command("list", cls=BaseCommand, short_help="list registered devices")
@click.option(
    "--long",
    "long_",
    is_flag=True,
    default=False,
    help="Show additional columns including project restrictions and contact.",
)
def list_all(long_: "bool" = False):
    with doni_error_handler("failed to list devices"):
        devices = doni_client().get("/v1/hardware/").json()["hardware"]
        table = make_table()
        table.add_column("Name")
        table.add_column("UUID")
        table.add_column("Registered at")
        table.add_column("Health")
        table.add_column("Last seen")
        if long_:
            table.add_column("Type")
            table.add_column("Restricted to")
            table.add_column("Contact")
            table.add_column("Local egress")
        for device in devices:
            balena_worker = None
            ok_workers, total_workers = 0, 0
            for worker in device["workers"]:
                total_workers += 1
                if worker["state"] == "STEADY":
                    ok_workers += 1
                if worker["worker_type"] == "balena":
                    balena_worker = worker
            registration_state = f"{ok_workers}/{total_workers}"
            row = [
                device["name"],
                device["uuid"],
                localize(device["created_at"]),
                registration_state,
                _last_seen_cell(balena_worker),
            ]
            if long_:
                projects = device["properties"].get("authorized_projects")
                row.append(device["properties"].get("machine_name") or "--")
                # An empty list blocks everyone. Only a missing one is public.
                row.append(
                    "public" if projects is None else ", ".join(projects) or "nobody"
                )
                row.append(device["properties"].get("contact_email") or "--")
                row.append(device["properties"].get("local_egress") or "--")
            table.add_row(*row)
        console.print(table)


@device.command(cls=BaseCommand, short_help="show registered device details")
@click.argument("device")
def show(device: "str"):
    with doni_error_handler("failed to fetch device"):
        doni = doni_client()
        uuid = resolve_device(doni, device)
        print_device(doni.get(f"/v1/hardware/{uuid}/").json())


@device.command(cls=BaseCommand, short_help="update registered device details")
@click.argument("device")
@click.option("--contact-email")
@click.option("--application-credential-id")
@click.option("--application-credential-secret")
@click.option(
    "--authorized-project",
    multiple=True,
    metavar="PROJECT",
    help="Project (name or ID) allowed to reserve the device. Repeat for multiple.",
)
@click.option(
    "--authorized-projects",
    help=(
        "Deprecated, use --authorized-project. Replaces all authorized projects with "
        "a comma-separated list."
    ),
)
@click.option(
    "--authorized-projects-reason",
    help="An optional display reason to explain why the device has restrictions.",
)
@click.option(
    "--local-egress",
    required=False,
    help="Can the device contact IPs on its local network",
    type=click.Choice(LOCAL_EGRESS),
)
@click.option(
    "--device-profile",
    "device_profiles",
    multiple=True,
    metavar="PROFILE",
    help="Device profile to add. Repeat for multiple.",
)
@click.option(
    "--unset",
    "unset",
    multiple=True,
    help="Property to clear. Repeat for multiple.",
)
def set(
    device: "str",
    contact_email: "str" = None,
    application_credential_id: "str" = None,
    application_credential_secret: "str" = None,
    authorized_project: "tuple[str, ...]" = (),
    authorized_projects: "str" = None,
    authorized_projects_reason: "str" = None,
    local_egress: "str" = None,
    device_profiles: "tuple[str, ...]" = (),
    unset: "tuple[str, ...]" = (),
):
    def patch_to(prop, value):
        return {"op": "add", "path": f"/properties/{prop}", "value": value}

    for prop in unset:
        if locals().get(prop):
            raise click.UsageError(
                f"Cannot both set and unset --{prop.replace('_', '-')}"
            )

    if authorized_project and (authorized_projects or "authorized_projects" in unset):
        raise click.UsageError(
            "Cannot combine --authorized-project with --authorized-projects or "
            "--unset authorized_projects"
        )

    with doni_error_handler("failed to fetch device"):
        doni = doni_client()
        uuid = resolve_device(doni, device)
        patch = []
        if contact_email:
            patch.append(patch_to("contact_email", contact_email))
        if application_credential_id:
            patch.append(
                patch_to("application_credential_id", application_credential_id)
            )
        if application_credential_secret:
            patch.append(
                patch_to("application_credential_secret", application_credential_secret)
            )
        if authorized_project:
            patch.append(
                add_to_list(doni, uuid, "authorized_projects", authorized_project)
            )
        if authorized_projects:
            patch.append(
                patch_to("authorized_projects", authorized_projects.split(","))
            )
        if authorized_projects_reason:
            patch.append(
                patch_to("authorized_projects_reason", authorized_projects_reason)
            )
        if local_egress:
            patch.append(patch_to("local_egress", local_egress))
        if device_profiles:
            patch.append(add_to_list(doni, uuid, "device_profiles", device_profiles))
        for prop in unset:
            patch.append({"op": "remove", "path": f"/properties/{prop}"})
        print_device(doni.patch(f"/v1/hardware/{uuid}/", json=patch).json())


@device.command(
    cls=BaseCommand, short_help="remove device profiles or authorized projects"
)
@click.argument("device")
@click.option(
    "--device-profile",
    "device_profiles",
    multiple=True,
    metavar="PROFILE",
    help="Device profile to remove. Repeat for multiple.",
)
@click.option(
    "--authorized-project",
    multiple=True,
    metavar="PROJECT",
    help=(
        "Project that may no longer reserve the device. Repeat for multiple. If none "
        "are left, nobody can reserve it."
    ),
)
def unset(
    device: "str",
    device_profiles: "tuple[str, ...]" = (),
    authorized_project: "tuple[str, ...]" = (),
):
    if not device_profiles and not authorized_project:
        raise click.UsageError("Specify what to unset")

    with doni_error_handler("failed to update device"):
        doni = doni_client()
        uuid = resolve_device(doni, device)
        patch = []
        if device_profiles:
            patch.append(
                remove_from_list(doni, uuid, "device_profiles", device_profiles)
            )
        if authorized_project:
            patch.append(
                remove_from_list(doni, uuid, "authorized_projects", authorized_project)
            )
        print_device(doni.patch(f"/v1/hardware/{uuid}/", json=patch).json())


@device.command(cls=BaseCommand, short_help="delete registered device")
@click.argument("device")
@click.option("--yes-i-really-really-mean-it", is_flag=True)
def delete(device: "str", yes_i_really_really_mean_it: "bool" = False):
    if not yes_i_really_really_mean_it:
        raise click.ClickException(
            "Are you sure? Specify --yes-i-really-really-mean-it if so. Deleting the "
            "device will clean up all record of its registration and will impact any "
            "current users of the device on the testbed."
        )
    with doni_error_handler("failed to delete device"):
        doni = doni_client()
        uuid = resolve_device(doni, device)
        doni.delete(f"/v1/hardware/{uuid}/")
        print("Successfully deleted device")


@device.command(cls=BaseCommand, short_help="force device re-sync")
@click.argument("device")
def sync(device: "str"):
    with doni_error_handler("failed to sync device"):
        doni = doni_client()
        uuid = resolve_device(doni, device)
        doni.post(f"/v1/hardware/{uuid}/sync/")
        print("Successfully started device re-sync")


@device.command(
    cls=BaseCommand, short_help="configure an OS image for a registered device"
)
@click.argument("device")
@click.option(
    "--image",
    metavar="IMAGE",
    help=(
        "Path to the raw disk image to configure. This should be a `.img` "
        "file. If not specified, `config.json` will be created, but not "
        "copied anywhere."
    ),
)
@click.option(
    "--boot-target-device",
    metavar="DEVICE",
    help=(
        "Storage device on the edge device where balenaOS will be installed "
        "on first boot (e.g. nvme0n1, mmcblk0). Sets installer.boot_target_devices "
        "in config.json."
    ),
)
@click.option(
    "--boot-migrate-force",
    is_flag=True,
    default=False,
    help=(
        "Automatically reboot into balenaOS after provisioning instead of "
        "shutting down. Sets installer.migrate.force in config.json."
    ),
)
def bake(
    device: "str",
    image: "str" = None,
    boot_target_device: "str" = None,
    boot_migrate_force: bool = False,
):

    config_file = Path("config.json")
    # Ensure we do not overwrite a `config.json` file on the user's system
    if config_file.exists():
        raise click.ClickException("'config.json' already exists!")

    device_hw = None
    with doni_error_handler("failed to bake device"):
        # Check for device in doni
        doni = doni_client()
        device_uuid = resolve_device(doni, device)
        device_hw = doni.get(f"/v1/hardware/{device_uuid}/").json()
        balena_workers = [
            worker
            for worker in device_hw["workers"]
            if worker["worker_type"] == "balena"
        ]

    if not balena_workers:
        raise click.ClickException(
            "Device is not enrolled with support for Balena, you may need to attempt "
            "registration again"
        )

    balena_worker = balena_workers[0]["state_details"]
    balena_device_api_key = balena_worker.get("device_api_key")
    balena_fleet_id = balena_worker.get("fleet_id")

    if not (balena_device_api_key and balena_fleet_id):
        raise click.ClickException(
            "Device has not finished enrollment in Balena yet. Please wait a minute "
            "and try again, or check the state of the registration to see if it is in "
            "error."
        )

    boot_part_id = 0
    # If image is present, find the boot partition
    if image:
        boot_part_id = find_boot_partition_id(image)

    # Copy existing config file. For an unconfigured OS, it seems this
    # just contains `deviceType`
    if image:
        try:
            config = read_config_json(image, boot_part_id, "config.json")
        except Exception:
            # This can fail for a number of reasons, mainly if the file for w/e reason
            # is not inside the image (or if that fils is malformed JSON?)
            console.print_exception()
            config = {}
    else:
        config = {}

    # Copy over needed keys to config
    config["uuid"] = device_uuid.replace("-", "").lower()
    config["hostname"] = device_hw["name"]
    config["applicationId"] = balena_fleet_id
    config["userId"] = None
    config["deviceApiKey"] = balena_device_api_key
    config["deviceApiKeys"] = {"api.balena-cloud.com": balena_device_api_key}
    config["registered_at"] = config["registeredAt"] = str(
        # Store in microseconds
        int(parse_date(device_hw["created_at"]).timestamp() * 1000)
    )
    # Sometimes the pre-baked config.json image has this set in its file
    if "apiKey" in config:
        del config["apiKey"]

    if boot_target_device or boot_migrate_force:
        installer = config.get("installer", {})
        if boot_target_device:
            installer["boot_target_devices"] = boot_target_device
        if boot_migrate_force:
            installer.setdefault("migrate", {})["force"] = True
        config["installer"] = installer

    config["appUpdatePollInterval"] = "60000"
    # This is the default Balena supervisor listen port
    config["listenPort"] = "48484"
    config["vpnPort"] = "443"
    config["apiEndpoint"] = "https://api.balena-cloud.com"
    config["vpnEndpoint"] = "vpn.balena-cloud.com"
    config["registryEndpoint"] = "registry2.balena-cloud.com"
    config["deltaEndpoint"] = "https://delta.balena-cloud.com"

    # Put config data back into image
    with config_file.open("w") as f:
        json.dump(config, f, indent=2)

    if image:
        write_config_json(image, boot_part_id, "config.json", config)

        try:
            written_config = read_config_json(image, boot_part_id, "config.json")
        except Exception as ex:
            print(ex)
            raise (ex)
        else:
            if config == written_config:
                print("Successfully patched image, verified config file")
            else:
                print("Written config does not match")
                exit(1)
        config_file.unlink()
    else:
        print("Created 'config.json'")


def doni_client(conn=None):
    if not conn:
        ctx = click.get_current_context()
        conn = openstack.connect(cloud=ctx.obj.get("os_cloud"))
    return adapter.Adapter(conn.session, interface="public", service_type="inventory")


def print_device(hardware):
    outer = Table(show_header=False, padding=(0, 0), pad_edge=False, show_edge=False)
    table = make_table()
    table.add_column("Property")
    table.add_column("Value")
    for prop, value in hardware["properties"].items():
        table.add_row(prop, format_value(value))
    title = Text()
    title.append(hardware["name"], style="bold green")
    title.append(" ── " + hardware["uuid"])
    outer.add_row(table)
    outer.add_row("Health details")
    workers = hardware["workers"]
    cols = [""] + [w["worker_type"] for w in workers]
    worker_table = make_table(*cols, header_style="blue")
    for key in ["state", "state_details", "observed_state"]:
        worker_table.add_row(*([key] + [format_value(w.get(key)) for w in workers]))
    outer.add_row(worker_table)
    console.print(Panel(outer, title=title, title_align="left"))


@contextlib.contextmanager
def doni_error_handler(default_message):
    try:
        yield
    except ksa_exc.AuthPluginException as auth_err:
        raise click.ClickException(f"{default_message}: {auth_err}")
    except ksa_exc.HttpError as http_err:
        try:
            message = http_err.response.json()["error"]
        except Exception:
            message = http_err.message
        raise click.ClickException(message)


def get_list(doni_client, uuid: "str", prop: "str") -> "list[str]":
    device = doni_client.get(f"/v1/hardware/{uuid}/").json()
    return device["properties"].get(prop, [])


def add_to_list(doni_client, uuid: "str", prop: "str", values: "tuple[str, ...]"):
    current = get_list(doni_client, uuid, prop)
    combined = list(dict.fromkeys([*current, *values]))
    return {"op": "add", "path": f"/properties/{prop}", "value": combined}


def remove_from_list(doni_client, uuid: "str", prop: "str", values: "tuple[str, ...]"):
    current = get_list(doni_client, uuid, prop)
    for value in values:
        if value not in current:
            raise click.ClickException(f"{value} is not set on this device")
    remaining = [v for v in current if v not in values]
    return {"op": "add", "path": f"/properties/{prop}", "value": remaining}


def resolve_device(doni_client, device_ref: "str"):
    try:
        uuid = str(UUID(device_ref))
    except ValueError:
        uuid = None
        for d in doni_client.get("/v1/hardware/").json()["hardware"]:
            if d["name"] == device_ref:
                uuid = d["uuid"]
                break

    if not uuid:
        raise click.ClickException(f"Device {device_ref} not found")

    return uuid


def parse_date(utc_datestr):
    if utc_datestr.endswith("Z"):
        utc_datestr = utc_datestr[:-1] + "+00:00"
    parsed = datetime.fromisoformat(utc_datestr)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def localize(utc_datestr):
    if not utc_datestr:
        return utc_datestr
    try:
        return parse_date(utc_datestr).astimezone().isoformat()
    except ValueError:
        return utc_datestr


def humanize_delta(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        h, m = divmod(seconds, 3600)
        return f"{h}h {m // 60}m"
    return f"{seconds // 86400}d"


def _last_seen_cell(balena_worker):
    if not balena_worker:
        return "--"
    observed = balena_worker.get("observed_state") or {}
    if not observed:
        return "--"
    if observed.get("is_online"):
        return "[green]online[/green]"
    last_event = observed.get("last_connectivity_event")
    if not last_event:
        return "--"
    delta = datetime.now(timezone.utc) - parse_date(last_event)
    duration = humanize_delta(int(delta.total_seconds()))
    return f"[red]offline for {duration}[/red]"


def format_value(value):
    if isinstance(value, dict) or isinstance(value, list):
        return yaml.dump(value).strip()
    return value


def make_table(*headers, **kwargs):
    kwargs.setdefault("show_header", True)
    kwargs.setdefault("header_style", "bold green")
    kwargs.setdefault("box", box.MINIMAL_HEAVY_HEAD)
    return Table(*headers, **kwargs)

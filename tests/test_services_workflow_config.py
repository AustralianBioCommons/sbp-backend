import pytest

from app.schemas.workflows.shared import WorkflowUserDetails
from app.services.cluster_utils import COLABFOLD_PROCESS_OPTIONS
from app.services.workflow_config_fetcher import render_workflow_config


@pytest.mark.parametrize("project", [None, "backend-project"])
@pytest.mark.parametrize("ip_address", ["", "1.2.3.4"])
def test_render_workflow_config_appends_pbs_options(tmp_path, project, ip_address):
    config = tmp_path / "workflow.config"
    config.write_text("// base configuration\n")

    result = render_workflow_config(
        str(config),
        user_details=WorkflowUserDetails(user_email="user@ex.com", ip_address=ip_address),
        gadi_project=project,
    )

    account = "dXNlckBleC5jb20=" + (":MS4yLjMuNA==" if ip_address else "")
    options = (f"-P {project} " if project else "") + f"-A {account}"
    assert result == (
        "// base configuration\n\nprocess {\n" f'    clusterOptions = "{options}"\n' "}\n"
    )
    assert "user@ex.com" not in result
    if ip_address:
        assert ip_address not in result


@pytest.mark.parametrize("process_options", [None, COLABFOLD_PROCESS_OPTIONS])
def test_render_workflow_config_without_pbs_preserves_base(tmp_path, process_options):
    config = tmp_path / "workflow.config"
    config.write_text('// base configuration\nprocess.executor = "awsbatch"\n')

    result = render_workflow_config(
        str(config),
        user_details=WorkflowUserDetails(user_email="user@ex.com", ip_address="1.2.3.4"),
        gadi_project="backend-project",
        pbs_enabled=False,
        process_options=process_options,
    )

    assert result == config.read_text()


def test_colabfold_workflows_append_resources_and_runtime_accounting(tmp_path):
    config = tmp_path / "workflow.config"
    base = "process { executor = 'pbspro' }\n"
    config.write_text(base)
    user = WorkflowUserDetails(user_email="user@example.com", ip_address="1.2.3.4")

    result = render_workflow_config(
        str(config),
        user_details=user,
        gadi_project="ab12",
        process_options=COLABFOLD_PROCESS_OPTIONS,
    )

    required = f"-P ab12 -A {user.get_encoded_account_details()}"
    assert result == base + (
        f'\nprocess {{\n    clusterOptions = "{required}"\n'
        "\n    withName: 'MMSEQS_COLABFOLDSEARCH' {\n"
        '        clusterOptions = "-l iointensive=2,ncpus=14,mem=128GB,'
        f'storage=gdata/if89+gdata/li87+gdata/yz52+scratch/yz52 {required}"\n'
        "    }\n"
        "}\n"
    )

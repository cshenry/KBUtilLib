"""KBase API utilities for interacting with KBase services and data."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder

from ...core.shared_env_utils import SharedEnvUtils
from ...installed_clients.AbstractHandleClient import AbstractHandle as HandleService
from ...installed_clients.WorkspaceClient import Workspace
from .kbase_endpoints import base_url as _base_url
from .kbase_endpoints import env_from_url, service_url

__all__ = ["KBWSUtils", "KBWSUtilsImpl"]

logger = logging.getLogger(__name__)


class KBWSUtils(SharedEnvUtils):
    """Utilities for interacting with KBase (Department of Energy Systems Biology
    Knowledgebase) APIs and services.

    Provides methods for authentication, data retrieval, workspace operations,
    type discovery, and other KBase-specific functionality.

    Key features:
    - Workspace object retrieval and storage
    - Type discovery and specification retrieval
    - Handle service integration for file downloads
    - Provenance tracking and logging
    """

    def __init__(
        self, kb_version: Optional[str] = "prod", max_retry: int = 3,  kbendpoint: Optional[str] = None, **kwargs: Any
    ) -> None:
        """Initialize KBase Workspace utilities."""
        super().__init__(**kwargs)
        self.kb_version = kb_version
        # Overrides kb_version based on kbendpoint, which is generally how SDK modules are configured
        if kbendpoint:
            kb_version = env_from_url(kbendpoint)
            self.kb_version = kb_version
        self.workspace_url = service_url("workspace", kb_version)
        self.shock_url = service_url("shock", kb_version)
        self.hs_url = service_url("handle_service", kb_version)
        self.cached_to_obj_path = {}
        self._ws_client = Workspace(
            self.workspace_url, token=self.get_token(namespace="kbase")
        )
        self.max_retry = max_retry
        self.hs_client = HandleService(
            self.hs_url, token=self.get_token(namespace="kbase")
        )
        self.ws_id = None
        self.ws_name = None

    def reset_attributes(self):
        """Resetting workspace elements related to a new method call."""
        super().reset_attributes()
        self.ws_id = None
        self.ws_name = None

    def initialize_call(
        self,
        method: str,
        params: Dict[str, Any],
        print_params: bool = False,
        no_print: List[str] = None,
        no_prov_params: List[str] = None,
    ) -> None:
        """Initialize workspace elements related to a new method call."""
        if not self.initialized:
            # Set workspace if provided
            if "workspace" in params:
                self.set_ws(params["workspace"])
            elif "output_workspace" in params:
                self.set_ws(params["output_workspace"])
        super().initialize_call(method, params, print_params, no_print, no_prov_params)

    def ws_client(self) -> Workspace:
        """Get the Workspace client.

        Returns:
            Workspace client instance
        """
        return self._ws_client

    # ── Narrative provenance (delegates to KBWSUtilsImpl) ───────────────
    # AppRunner(record_narrative_provenance=True) calls resolve_narrative and
    # audit_callback calls append_app_run_audit on whatever ``ws`` it was given.
    # Those live on KBWSUtilsImpl; without these delegates a legacy KBWSUtils
    # raised AttributeError at submit time. This class IS a SharedEnvUtils,
    # so it serves as the Impl's env (same token, same kb_version).

    def _narrative_impl(self) -> "KBWSUtilsImpl":
        impl = getattr(self, "_narrative_impl_obj", None)
        if impl is None:
            impl = KBWSUtilsImpl(self, kb_version=self.kb_version)
            self._narrative_impl_obj = impl
        return impl

    def find_narrative_in_workspace(self, workspace_id: int) -> Optional[str]:
        return self._narrative_impl().find_narrative_in_workspace(workspace_id)

    def create_narrative(self, title: str = "KBUtilLib run") -> str:
        return self._narrative_impl().create_narrative(title)

    def resolve_narrative(self, workspace_id: int, narrative_ref: Optional[str] = None) -> str:
        return self._narrative_impl().resolve_narrative(workspace_id, narrative_ref)

    def append_app_run_audit(self, narrative_ref: str, workspace_id: int, *, job_store: Any = None, **kw: Any) -> str:
        return self._narrative_impl().append_app_run_audit(narrative_ref, workspace_id, job_store=job_store, **kw)

    def set_ws(self, workspace):
        if self.ws_id == workspace or self.ws_name == workspace:
            return
        if not isinstance(workspace, str) or re.search("^\\d+$", workspace) != None:
            if isinstance(workspace, str):
                workspace = int(workspace)
            self.ws_id = workspace
            info = self.ws_client().get_workspace_info({"id": workspace})
            self.ws_name = info[1]
        else:
            self.ws_name = workspace
            info = self.ws_client().get_workspace_info({"workspace": workspace})
            self.ws_id = info[0]

    def get_base_url_from_version(self, version):
        """Return the services base URL for a KBase environment.

        Delegates to :func:`kbase_endpoints.base_url`.  Kept for
        backward compatibility with existing callers.
        """
        try:
            return _base_url(version)
        except ValueError:
            self.log_critical("Unknown workspace version: " + version)
            return _base_url("prod")

    def download_blob_file(self, handle_id, file_path):
        headers = {"Authorization": "OAuth " + self.get_token(namespace="kbase")}
        hs = self.hs_client
        handles = hs.hids_to_handles([handle_id])
        shock_id = handles[0]["id"]
        node_url = self.shock_url + "/node/" + shock_id
        r = requests.get(node_url, headers=headers, allow_redirects=True)
        errtxt = ("Error downloading file from shock " + "node {}: ").format(shock_id)
        if not r.ok:
            print(json.loads(r.content)["error"][0])
            return None
        resp_obj = r.json()
        size = resp_obj["data"]["file"]["size"]
        if not size:
            print(f"Node {shock_id} has no file")
            return None
        node_file_name = resp_obj["data"]["file"]["name"]
        attributes = resp_obj["data"]["attributes"]
        # Making the directory if it doesn't exist
        dir = os.path.dirname(file_path)
        os.makedirs(dir, exist_ok=True)
        # Adding filename to the end of the directory
        if os.path.isdir(file_path):
            file_path = os.path.join(file_path, node_file_name)
        with open(file_path, "wb") as fhandle:
            with requests.get(
                node_url + "?download_raw",
                stream=True,
                headers=headers,
                allow_redirects=True,
            ) as r:
                if not r.ok:
                    print(json.loads(r.content)["error"][0])
                    return None
                for chunk in r.iter_content(1024):
                    if not chunk:
                        break
                    fhandle.write(chunk)
        return file_path

    def upload_blob_file(self, filepath):
        """Upload a file to Shock/Blobstore and return a handle.

        Uses ``requests_toolbelt.MultipartEncoder`` for a true streaming POST so
        that memory usage stays flat (O(chunk size)) regardless of file size.

        .. note::
            **Cloudflare edge cap (~5–9 GB).**  When connecting through the
            public ``kbase.us`` Cloudflare edge (i.e. from outside the KBase
            network), the edge terminates single POST bodies at roughly 5–9 GB
            with HTTP 413.  The streaming encoder fixes the 2× RAM blow-up
            present in the old buffered approach, but it cannot circumvent the
            edge size limit.  For files larger than ~5 GB upload from outside
            KBase, use the Globus staging + ``import_reads_from_staging`` EE2
            path instead.

        Args:
            filepath: Path to file to upload

        Returns:
            Tuple of (shock_id, handle_id)
        """
        self.log_info(f"Uploading file to Shock: {filepath}")

        filename = os.path.basename(filepath)
        filesize = os.path.getsize(filepath)

        with open(filepath, "rb") as f:
            # Shock requires each multipart part to carry a Content-Length header
            # ("Valid Content-Length header >= 0 required for upload form part").
            # MultipartEncoder's streaming parts omit it by default, so add it
            # explicitly via the 4-tuple (filename, fileobj, content_type, headers).
            encoder = MultipartEncoder(
                fields={"upload": (
                    filename,
                    f,
                    "application/octet-stream",
                    {"Content-Length": str(filesize)},
                )}
            )
            headers = {
                "Authorization": "OAuth " + self.get_token(namespace="kbase"),
                "Content-Type": encoder.content_type,
            }
            r = requests.post(
                self.shock_url + "/node",
                headers=headers,
                data=encoder,
                allow_redirects=True,
            )

            if not r.ok:
                error_msg = r.text
                try:
                    error_data = r.json()
                    error_msg = error_data.get("error", [r.text])[0]
                except:
                    pass
                raise RuntimeError(f"Failed to upload file to Shock: {error_msg}")

            shock_node = r.json()["data"]
            shock_id = shock_node["id"]

        # Create handle
        hs = self.hs_client
        handle = hs.persist_handle(
            {
                "id": shock_id,
                "type": "shock",
                "url": self.shock_url,
            }
        )
        handle_id = handle

        self.log_info(f"File uploaded to Shock: {shock_id}, Handle: {handle_id}")
        return shock_id, handle_id

    def save_ws_object(self, objid, workspace, obj_json, obj_type):
        self.set_ws(workspace)
        prov_actions = (
            self.get_provenance()
            if self.method not in (None, "", "Unknown")
            else []
        )
        params = {
            "id": self.ws_id,
            "objects": [
                {
                    "data": obj_json,
                    "name": objid,
                    "type": obj_type,
                    "meta": {},
                    "provenance": prov_actions,
                }
            ],
        }
        self.obj_created.append(
            {"ref": self.create_ref(objid, self.ws_name), "description": ""}
        )
        return self.ws_client().save_objects(params)

    def set_provenance(self,method="unknown",description=None,input_objects=[],params={},service="unknown",version=0):
        self.method = method
        self.input_objects = input_objects
        self.params = params
        self.service = service
        self.version = version
        if description:
            self.description = description
        else:
            self.description = method

    def get_provenance(self) -> List[Dict[str, Any]]:
        """Generate provenance information for workspace operations.

        Returns:
            Provenance data list
        """
        return [
            {
                "description": self.description,
                "input_ws_objects": self.input_objects,
                "method": self.method,
                "script_command_line": "",
                "method_params": [self.params],
                "service": (
                    self.service
                    if self.service not in (None, "", "Unknown")
                    else self.name
                ),
                "service_ver": self.version,
            }
        ]

    def list_ws_objects(self, wsid_or_ref, type=None, include_metadata=True):
        """List objects in a workspace"""
        ws_client = self.ws_client()
        done = False
        skip = 0
        full_output = {}
        start_after = None
        while not done:
            input = {}
            if type:
                input["type"] = type
            if include_metadata:
                input["includeMetadata"] = 1
            else:
                input["includeMetadata"] = 0
            if isinstance(wsid_or_ref, int):
                input["ids"] = [wsid_or_ref]
                wsid_or_ref = str(wsid_or_ref)
            else:
                input["workspaces"] = [wsid_or_ref]

            if start_after:
                input["startafter"] = start_after
            output = ws_client.list_objects(input)
            # An empty page means the workspace has zero (matching)
            # objects -- nothing to paginate from, so skip the start_after
            # bookkeeping (latent bug: `output[-1]` used to IndexError on
            # a bare/type-filtered-empty workspace).
            if output:
                start_after = wsid_or_ref + "/" + str(output[-1][0])
                for item in output:
                    full_output[item[1]] = item
            if len(output) < 5000:
                done = True
        return full_output

    def process_ws_ids(self, id_or_ref, workspace=None, no_ref=False):
        """IDs should always be processed through this function so we can interchangeably use
        refs, IDs, and names for workspaces and objects
        """
        objspec = {}
        if len(id_or_ref.split(";")) > 1:
            objspec["to_obj_ref_path"] = id_or_ref.split(";")[0:-1]
            id_or_ref = id_or_ref.split(";")[-1]

        if len(id_or_ref.split("/")) > 1:
            if no_ref:
                array = id_or_ref.split("/")
                workspace = array[0]
                id_or_ref = array[1]
            else:
                objspec["ref"] = id_or_ref

        if "ref" not in objspec:
            if isinstance(workspace, int):
                objspec["wsid"] = workspace
            else:
                objspec["workspace"] = workspace
            if isinstance(id_or_ref, int):
                objspec["objid"] = id_or_ref
            else:
                objspec["name"] = id_or_ref
        return objspec

    def get_object_info(self, id_or_ref, ws=None):
        ws_identities = [self.process_ws_ids(id_or_ref, ws)]
        return self.ws_client().get_object_info(ws_identities, 1)[0]

    def get_object(self, id_or_ref, ws=None):
        res = self.ws_get_objects({"objects": [self.process_ws_ids(id_or_ref, ws)]})
        if res is None:
            return None
        return res["data"][0]

    def ws_get_objects(self, args):
        """All functions calling get_objects2 should call this function to ensure they get the retry
        code because workspace periodically times out
        :param args:
        :return:
        """
        tries = 0
        while tries < self.max_retry:
            try:
                return self.ws_client().get_objects2(args)
            except Exception as e:
                self.log_warning(
                    "Workspace get_objects2 call failed [%s:%s - %s]. Trying again! Error: %s"
                    % (sys.exc_info()[0], sys.exc_info()[1], sys.exc_info()[2], str(e))
                )
                tries += 1
                time.sleep(10)  # Give half second
        self.log_warning(
            "get_objects2 failed after multiple tries: %s" % sys.exc_info()[0]
        )
        raise

    def wsinfo_to_ref(self, info):
        return str(info[6]) + "/" + str(info[0]) + "/" + str(info[4])

    def create_ref(self, id_or_ref, ws=None):
        if isinstance(id_or_ref, int):
            id_or_ref = str(id_or_ref)
        if len(id_or_ref.split("/")) > 1:
            return id_or_ref
        if isinstance(ws, int):
            ws = str(ws)
        return ws + "/" + id_or_ref

    def is_ref(self, ref_string: str) -> bool:
        """Check if a string is a valid KBase workspace reference.

        A valid KBase reference has one of the following formats:
        - wsid/objid (e.g., "123/456")
        - wsid/objid/version (e.g., "123/456/1")
        - wsname/objname (e.g., "MyWorkspace/MyObject")
        - wsname/objname/version (e.g., "MyWorkspace/MyObject/1")

        Args:
            ref_string: String to check

        Returns:
            bool: True if the string appears to be a valid KBase reference
        """
        if not isinstance(ref_string, str):
            return False

        parts = ref_string.split("/")

        # Must have 2 or 3 parts (ws/obj or ws/obj/ver)
        if len(parts) < 2 or len(parts) > 3:
            return False

        # Each part must be non-empty
        if any(not part.strip() for part in parts):
            return False

        # If 3 parts, the version (last part) should be numeric
        if len(parts) == 3:
            try:
                int(parts[2])
            except ValueError:
                return False

        return True

    def list_all_types(
        self, include_empty_modules: bool = False, track_provenance: bool = False
    ) -> List[str]:
        """List all released types from all modules in the KBase Workspace.

        Retrieves a complete list of all available datatypes in the KBase type system,
        returning them as a flat list of type strings in the format "Module.TypeName".

        Args:
            include_empty_modules (bool): If True, include modules with no released types.
                                          Defaults to False.
            track_provenance (bool): If True, track this operation in provenance.
                                    Defaults to False.

        Returns:
            list: List of type strings (e.g., ['KBaseGenomes.Genome',
                  'KBaseGenomeAnnotations.Assembly', 'KBaseFBA.FBAModel', ...])

        Raises:
            Exception: If workspace API call fails or authentication is invalid

        Example:
            >>> utils = KBWSUtils()
            >>> all_types = utils.list_all_types()
            >>> print(f"Found {len(all_types)} types")
            >>> # Filter for genome-related types
            >>> genome_types = [t for t in all_types if 'Genome' in t]
        """
        if track_provenance:
            self.initialize_call(
                "list_all_types", {"include_empty_modules": include_empty_modules}
            )

        self.logger.info(
            f"Retrieving all types from workspace (include_empty_modules={include_empty_modules})"
        )
        try:
            # Call the workspace API to retrieve all types
            # Convert boolean to integer (0 or 1) as the API expects a Long type
            result = self._ws_client.list_all_types(
                {"with_empty_modules": 1 if include_empty_modules else 0}
            )
            self.logger.debug(f"Workspace API returned {len(result)} modules")

            # Transform nested dict to flat list of type strings
            type_list = []
            for module, types in result.items():
                for typename, version in types.items():
                    type_list.append(f"{module}.{typename}")

            self.logger.info(f"Successfully retrieved {len(type_list)} types")
            return type_list
        except Exception as e:
            raise Exception(f"Failed to list all types from workspace: {str(e)}")

    def get_type_specs(
        self, type_list: List[str], track_provenance: bool = False
    ) -> Dict[str, Any]:
        """Retrieve detailed specifications for specific datatypes.

        Fetches complete type information including JSON schemas, descriptions,
        and metadata for a list of KBase datatypes.

        Args:
            type_list (list): List of type strings to retrieve specs for.
                             Can be with or without versions (e.g., ['KBaseGenomes.Genome',
                             'KBaseGenomeAnnotations.Assembly-5.0'])
            track_provenance (bool): If True, track this operation in provenance.
                                    Defaults to False.

        Returns:
            dict: Dictionary mapping type strings to their full specifications.
                  Each specification includes:
                  - type_def: Type definition string
                  - description: Type description
                  - spec_def: KIDL specification text
                  - json_schema: JSON schema for validation
                  - module_vers: List of module versions
                  - type_vers: List of type versions
                  - Other metadata from get_type_info

        Raises:
            ValueError: If type_list is empty or not a list
            Exception: If any type doesn't exist or API call fails

        Example:
            >>> utils = KBWSUtils()
            >>> specs = utils.get_type_specs(['KBaseGenomes.Genome', 'KBaseFBA.FBAModel'])
            >>> genome_spec = specs['KBaseGenomes.Genome']
            >>> print(genome_spec['description'])
            >>> print(genome_spec['json_schema'])
        """
        # Validate input parameters
        if not isinstance(type_list, list):
            raise ValueError("type_list must be a list")
        if len(type_list) == 0:
            raise ValueError("type_list cannot be empty")

        if track_provenance:
            self.initialize_call("get_type_specs", {"type_list": type_list})

        self.logger.info(f"Retrieving type specifications for {len(type_list)} types")

        # Initialize empty result dictionary
        specs = {}

        try:
            # Implement loop: for each type_string, call get_type_info and store in specs dict
            for type_string in type_list:
                try:
                    self.logger.debug(f"Retrieving spec for type: {type_string}")
                    type_info = self._ws_client.get_type_info(type_string)
                    specs[type_string] = type_info
                    self.logger.debug(f"Successfully retrieved spec for: {type_string}")
                except Exception as e:
                    # Provide clear error message indicating which type failed
                    raise Exception(
                        f"Failed to retrieve spec for type '{type_string}': {str(e)}"
                    )

            self.logger.info(f"Successfully retrieved {len(specs)} type specifications")
            return specs
        except Exception as e:
            if "Failed to retrieve spec for type" in str(e):
                # Re-raise the specific error from the loop
                raise
            else:
                # Wrap other errors with context
                raise Exception(f"Failed to retrieve type specifications: {str(e)}")

    def object_url(self, id_or_ref, ws=None):
        """Get the data viewer URL for a KBase object.

        Args:
            id_or_ref: Object ID or reference
            ws: Workspace ID (optional)

        Returns:
            Object URL
        """
        if ws != None:
            return f"https://narrative.kbase.us/legacy/dataview/{ws}/{id_or_ref}"
        else:
            return f"https://narrative.kbase.us/legacy/dataview/{id_or_ref}"

    # Function to register a typespec (requires admin permissions)
    def register_typespec_dryrun(self, typespec, new_types, dryrun=True):
        """Register a typespec module with the workspace.

        Args:
            ws_client: Workspace client
            typespec: KIDL typespec string
            new_types: List of type names to make available
            dryrun: If True, only test compilation without saving

        Returns:
            JSON schemas for the types if successful
        """
        print("Note: Registering new typespecs requires:")
        print("  1. Module ownership (request via request_module_ownership)")
        print("  2. Admin approval for new modules")
        print("  3. Valid KIDL syntax")
        params = {
            "spec": typespec,
            "new_types": new_types,
            "dryrun": 1 if dryrun else 0,
        }

        try:
            result = self._ws_client.register_typespec(params)
            return result
        except Exception as e:
            return {"error": str(e)}

    def request_module_ownership(self, module_name):
        """Request ownership of a module name.

        Args:
            ws_client: Workspace client
            module_name: Name of the module to request

        Returns:
            Success status
        """
        try:
            self._ws_client.request_module_ownership(module_name)
            return {
                "status": "success",
                "message": f"Requested ownership of {module_name}",
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def list_module_versions(self, module_name):
        """List all versions of a module.

        Args:
            ws_client: Workspace client
            module_name: Module name

        Returns:
            Module version information
        """
        try:
            result = self._ws_client.list_module_versions({"mod": module_name})
            return result
        except Exception as e:
            return {"error": str(e)}

    def get_module_info(self, module_name, version=None):
        """Get detailed information about a module.

        Args:
            ws_client: Workspace client
            module_name: Module name
            version: Optional specific version

        Returns:
            Module information including spec and types
        """
        params = {"mod": module_name}
        if version:
            params["ver"] = version

        try:
            result = self._ws_client.get_module_info(params)
            return result
        except Exception as e:
            return {"error": str(e)}

    def release_module(self, module_name):
        """Release a module for general use.

        Args:
            ws_client: Workspace client
            module_name: Module name to release

        Returns:
            List of released types
        """
        try:
            result = self._ws_client.release_module(module_name)
            return {"status": "success", "released_types": result}
        except Exception as e:
            return {"status": "error", "message": str(e)}


# ── Composition-based implementation ─────────────────────────────────────

class KBWSUtilsImpl:
    """Composition-based workspace utilities.

    Holds a :class:`SharedEnvUtils` instance instead of inheriting from it.
    All public methods are preserved from the legacy ``KBWSUtils``.
    """

    def __init__(
        self,
        env: SharedEnvUtils,
        kb_version: str = "prod",
        max_retry: int = 3,
        kbendpoint: Optional[str] = None,
    ) -> None:
        self._env = env
        self.kb_version = kb_version
        if kbendpoint:
            kb_version = env_from_url(kbendpoint)
            self.kb_version = kb_version
        self.workspace_url = service_url("workspace", kb_version)
        self.shock_url = service_url("shock", kb_version)
        self.hs_url = service_url("handle_service", kb_version)
        self.cached_to_obj_path: Dict[str, Any] = {}
        self._ws_client = Workspace(
            self.workspace_url, token=env.get_token(namespace="kbase")
        )
        self.max_retry = max_retry
        self.hs_client = HandleService(
            self.hs_url, token=env.get_token(namespace="kbase")
        )
        self.ws_id: Optional[int] = None
        self.ws_name: Optional[str] = None
        # Provenance state (from BaseUtils)
        self.obj_created: List[Any] = []
        self.input_objects: List[Any] = []
        self.method = "Unknown"
        self.params: Dict[str, Any] = {}
        self.initialized = False
        self.description = "Unknown"
        self.name = "KBWSUtilsImpl"
        self.service = "Unknown"
        self.version = "Unknown"
        self.working_dir: Optional[str] = None
        # Narrative-provenance (PRD Piece B) -- lazily-constructed dynamic
        # NarrativeService client; None until first needed.
        self._narrative_service = None

    # -- Env / logger delegation ------------------------------------------

    @property
    def env(self) -> SharedEnvUtils:
        return self._env

    def get_token(self, namespace: str = "kbase") -> str:
        return self._env.get_token(namespace=namespace)

    def get_config(self, section: str, key: str = None) -> Any:
        return self._env.get_config(section, key)

    def log_info(self, msg: str) -> None:
        logger.info(msg)

    def log_warning(self, msg: str, *args) -> None:
        logger.warning(msg, *args)

    def log_error(self, msg: str) -> None:
        logger.error(msg)

    def log_debug(self, msg: str) -> None:
        logger.debug(msg)

    def log_critical(self, msg: str) -> None:
        logger.critical(msg)

    def reset_attributes(self) -> None:
        self.obj_created = []
        self.input_objects = []
        self.method = "Unknown"
        self.params = {}
        self.initialized = False
        self.description = "Unknown"
        self.ws_id = None
        self.ws_name = None

    def initialize_call(
        self,
        method: str,
        params: Dict[str, Any],
        print_params: bool = False,
        no_print: List[str] = None,
        no_prov_params: List[str] = None,
    ) -> None:
        if no_print is None:
            no_print = []
        if no_prov_params is None:
            no_prov_params = []
        if not self.initialized:
            self.obj_created = []
            self.input_objects = []
            self.method = method
            filtered_params = {k: v for k, v in params.items() if k not in no_prov_params}
            self.params = filtered_params.copy()
            self.initialized = True
            if "workspace" in params:
                self.set_ws(params["workspace"])
            elif "output_workspace" in params:
                self.set_ws(params["output_workspace"])

    def validate_args(self, params, required, defaults):
        for item in required:
            if item not in params:
                raise ValueError(f"Required argument {item} is missing!")
        for key, value in defaults.items():
            if key not in params:
                params[key] = value
        return params

    def const_util_rxn_prefixes(self):
        return ["EXF", "EX_", "SK_", "DM_", "bio"]

    # -- Workspace methods (bodies identical to KBWSUtils) ----------------

    def ws_client(self) -> Workspace:
        return self._ws_client

    def set_ws(self, workspace) -> None:
        if self.ws_id == workspace or self.ws_name == workspace:
            return
        if not isinstance(workspace, str) or re.search(r"^\d+$", workspace) is not None:
            if isinstance(workspace, str):
                workspace = int(workspace)
            self.ws_id = workspace
            info = self.ws_client().get_workspace_info({"id": workspace})
            self.ws_name = info[1]
        else:
            self.ws_name = workspace
            info = self.ws_client().get_workspace_info({"workspace": workspace})
            self.ws_id = info[0]

    def get_base_url_from_version(self, version):
        try:
            return _base_url(version)
        except ValueError:
            logger.critical("Unknown workspace version: " + version)
            return _base_url("prod")

    def download_blob_file(self, handle_id, file_path):
        headers = {"Authorization": "OAuth " + self.get_token(namespace="kbase")}
        hs = self.hs_client
        handles = hs.hids_to_handles([handle_id])
        shock_id = handles[0]["id"]
        node_url = self.shock_url + "/node/" + shock_id
        r = requests.get(node_url, headers=headers, allow_redirects=True)
        if not r.ok:
            print(json.loads(r.content)["error"][0])
            return None
        resp_obj = r.json()
        size = resp_obj["data"]["file"]["size"]
        if not size:
            print(f"Node {shock_id} has no file")
            return None
        node_file_name = resp_obj["data"]["file"]["name"]
        dir = os.path.dirname(file_path)
        os.makedirs(dir, exist_ok=True)
        if os.path.isdir(file_path):
            file_path = os.path.join(file_path, node_file_name)
        with open(file_path, "wb") as fhandle:
            with requests.get(
                node_url + "?download_raw",
                stream=True,
                headers=headers,
                allow_redirects=True,
            ) as r:
                if not r.ok:
                    print(json.loads(r.content)["error"][0])
                    return None
                for chunk in r.iter_content(1024):
                    if not chunk:
                        break
                    fhandle.write(chunk)
        return file_path

    def upload_blob_file(self, filepath):
        """Upload a file to Shock/Blobstore and return a handle.

        Uses ``requests_toolbelt.MultipartEncoder`` for a streaming POST so
        memory stays flat regardless of file size (fixes the 2× RAM blow-up
        from the old buffered ``files=`` approach).

        .. note::
            **Cloudflare edge cap (~5–9 GB).**  From outside the KBase
            network, the Cloudflare edge terminates single POST bodies at
            roughly 5–9 GB with HTTP 413.  Streaming fixes memory; it cannot
            bypass the edge size limit.  For files larger than ~5 GB, use the
            Globus staging + ``import_reads_from_staging`` EE2 path.

        Args:
            filepath: Path to file to upload

        Returns:
            Tuple of (shock_id, handle_id)
        """
        logger.info(f"Uploading file to Shock: {filepath}")
        filename = os.path.basename(filepath)
        filesize = os.path.getsize(filepath)
        with open(filepath, "rb") as f:
            # Shock requires each multipart part to carry a Content-Length header
            # ("Valid Content-Length header >= 0 required for upload form part").
            # MultipartEncoder's streaming parts omit it by default, so add it
            # explicitly via the 4-tuple (filename, fileobj, content_type, headers).
            encoder = MultipartEncoder(
                fields={"upload": (
                    filename,
                    f,
                    "application/octet-stream",
                    {"Content-Length": str(filesize)},
                )}
            )
            headers = {
                "Authorization": "OAuth " + self.get_token(namespace="kbase"),
                "Content-Type": encoder.content_type,
            }
            r = requests.post(
                self.shock_url + "/node",
                headers=headers,
                data=encoder,
                allow_redirects=True,
            )
            if not r.ok:
                error_msg = r.text
                try:
                    error_data = r.json()
                    error_msg = error_data.get("error", [r.text])[0]
                except Exception:
                    pass
                raise RuntimeError(f"Failed to upload file to Shock: {error_msg}")
            shock_node = r.json()["data"]
            shock_id = shock_node["id"]
        hs = self.hs_client
        handle = hs.persist_handle({"id": shock_id, "type": "shock", "url": self.shock_url})
        handle_id = handle
        logger.info(f"File uploaded to Shock: {shock_id}, Handle: {handle_id}")
        return shock_id, handle_id

    def save_ws_object(self, objid, workspace, obj_json, obj_type):
        self.set_ws(workspace)
        prov_actions = (
            self.get_provenance()
            if self.method not in (None, "", "Unknown")
            else []
        )
        params = {
            "id": self.ws_id,
            "objects": [{"data": obj_json, "name": objid, "type": obj_type, "meta": {}, "provenance": prov_actions}],
        }
        self.obj_created.append({"ref": self.create_ref(objid, self.ws_name), "description": ""})
        return self.ws_client().save_objects(params)

    def set_provenance(self, method="unknown", description=None, input_objects=[], params={}, service="unknown", version=0):
        self.method = method
        self.input_objects = input_objects
        self.params = params
        self.service = service
        self.version = version
        self.description = description or method

    def get_provenance(self) -> List[Dict[str, Any]]:
        return [
            {
                "description": self.description,
                "input_ws_objects": self.input_objects,
                "method": self.method,
                "script_command_line": "",
                "method_params": [self.params],
                "service": (
                    self.service
                    if self.service not in (None, "", "Unknown")
                    else self.name
                ),
                "service_ver": self.version,
            }
        ]

    # -- Narrative provenance (PRD Piece B) --------------------------------
    #
    # Ports narrative-connector's render-from-ledger pattern (read-only
    # reference: ~/king-stack/narrative-connector/src/narrative_connector/
    # narrative_append.py + clients/narrative_service.py) onto KBUtilLib's
    # own SQLite job ledger. Opt-in, driven from AppRunner.run_app /
    # AppRunner.audit_callback -- nothing here fires unless a caller
    # explicitly resolves or renders a Narrative.

    def _narrative_service_client(self):
        """Lazily-constructed :class:`NarrativeService` client.

        Resolves the NarrativeService URL DYNAMICALLY via ServiceWizard
        (``kbase_endpoints.service_url("service_wizard", ...)`` +
        ``BaseClient(lookup_url=True)``) -- no new static endpoint is
        added to ``kbase_endpoints.py``.
        """
        if self._narrative_service is None:
            from ...installed_clients.NarrativeServiceClient import NarrativeService

            wizard_url = service_url("service_wizard", self.kb_version)
            self._narrative_service = NarrativeService(
                url=wizard_url, token=self.get_token(namespace="kbase"),
            )
        return self._narrative_service

    def find_narrative_in_workspace(self, workspace_id: int) -> Optional[str]:
        """Discover an existing Narrative in *workspace_id* (PRD Piece B
        resolution step 2): the workspace's ``narrative`` metadata pointer,
        else a ``KBaseNarrative.Narrative`` object located by a type scan.
        Returns a ``wsid/objid`` ref, or ``None`` if the workspace is bare.
        """
        try:
            info = self._ws_client.get_workspace_info({"id": workspace_id})
        except Exception:
            logger.warning(
                "find_narrative_in_workspace: get_workspace_info(%s) failed",
                workspace_id,
            )
            return None
        meta = info[8] if isinstance(info, (list, tuple)) and len(info) > 8 else {}
        if isinstance(meta, dict):
            narrative_objid = meta.get("narrative")
            if narrative_objid:
                try:
                    return f"{workspace_id}/{int(narrative_objid)}"
                except (TypeError, ValueError):
                    pass
        objects = self.list_ws_objects(workspace_id, type="KBaseNarrative.Narrative")
        if objects:
            obj_info = next(iter(objects.values()))
            # object_info tuple: (objid, name, type, date, ver, owner, wsid, ...)
            return f"{obj_info[6]}/{obj_info[0]}/{obj_info[4]}"
        return None

    def create_narrative(self, title: str = "KBUtilLib run") -> str:
        """Auto-create a Narrative via ``NarrativeService.create_new_narrative``
        (PRD Piece B resolution step 3, used only when no Narrative was
        found by :meth:`find_narrative_in_workspace`).

        NOTE: the real NarrativeService wire API has no workspace-targeting
        parameter -- ``create_new_narrative`` always mints a FRESH Workspace
        alongside the new Narrative (verified against the live
        ``NarrativeService.spec``; see ``NarrativeServiceClient``'s
        docstring). KBUtilLib cannot attach the created Narrative to a
        pre-existing workspace through this call; this mirrors nc's own
        one-per-session auto-create behavior.
        """
        params = {"markdown": "", "title": title, "includeIntroCell": 1}
        result = self._narrative_service_client().create_new_narrative(params)
        # The live service returns both infos as structs (dicts keyed id/wsid/...),
        # per NarrativeService.spec; older clients documented tuples. Accept both.
        narrative_info = result.get("narrativeInfo") or {}
        ws_info = result.get("workspaceInfo") or {}
        if isinstance(narrative_info, dict):
            objid, wsid = narrative_info.get("id"), narrative_info.get("wsid")
        elif len(narrative_info) >= 5:
            objid, wsid = narrative_info[0], (narrative_info[6] if len(narrative_info) > 6 else None)
        else:
            objid, wsid = None, None
        if isinstance(ws_info, dict):
            wsid = ws_info.get("id", wsid)
        elif ws_info:
            wsid = ws_info[0]
        if objid is None or wsid is None:
            raise RuntimeError(
                f"create_new_narrative returned an unexpected shape: "
                f"workspaceInfo={ws_info!r} narrativeInfo={narrative_info!r}"
            )
        return f"{wsid}/{objid}"

    def resolve_narrative(
        self, workspace_id: int, narrative_ref: Optional[str] = None
    ) -> str:
        """Resolve the target Narrative for *workspace_id* per the PRD
        precedence: explicit ``narrative_ref`` > discover-existing >
        auto-create. Called at EE2 submit time by ``AppRunner.run_app``
        when ``record_narrative_provenance=True``."""
        if narrative_ref:
            return narrative_ref
        existing = self.find_narrative_in_workspace(workspace_id)
        if existing:
            return existing
        return self.create_narrative()

    def append_app_run_audit(
        self,
        narrative_ref: str,
        workspace_id: int,
        *,
        job_store: Any = None,
        cells: Any = ("audit",),
        get_spec: Any = None,
    ) -> str:
        """Render the COMPLETE app-run audit block for *workspace_id* into
        the Narrative at *narrative_ref*, idempotently.

        Ported from nc's ``_read_modify_write_once``: fetch the LATEST
        Narrative version, preserve ``cells[0]`` (the intro), strip every
        cell whose ``metadata.kbase.audit`` is truthy, re-render the
        complete audit block from the SQLite ``jobs`` table filtered by
        *workspace_id*, reassemble ``intro + audit + other`` cells, and
        ``save_objects`` with recomputed Navigator metadata. Because every
        call renders the COMPLETE block from the ledger, concurrent /
        last-writer-wins saves converge instead of duplicating cells.

        Args:
            narrative_ref: ``wsid/objid`` or ``wsid/objid/ver`` UPA of the
                target Narrative. Any version suffix is stripped -- the
                LATEST version is always fetched.
            workspace_id: The EE2 jobs' workspace id; the local SQLite
                ledger is filtered by this to build the audit block.
            job_store: Optional :class:`~kbutillib.kb_job_utils.store.JobStore`
                override (tests inject an in-memory/temp-file store here).
                Defaults to the standard ``~/.kbjobs/kbjobs.db`` store.
            cells: Which cells to render: ``"audit"`` (markdown, the default),
                ``"app"`` (native app cells, see :mod:`.kb_narrative_app_cells`),
                or both. Only the kinds named are re-rendered; the other kind
                already in the Narrative is kept as it is. App cells the
                Narrative interface made are never touched, and a job that
                already has one is not given a second.
            get_spec: ``(app_id, tag) -> spec`` for app cells. Defaults to
                :meth:`NMSSpecCache.app_cell_spec`.

        Returns:
            The new Narrative UPA (``wsid/objid/version``) after the save.
        """
        from ...kb_job_utils.store import JobStore
        from .kb_narrative_audit import (
            compute_narrative_meta,
            data_dependencies_from_records,
            is_audit_cell,
            render_audit_cells,
            to_latest_ref,
        )

        from .kb_narrative_app_cells import cell_job_id, is_kbutillib_cell, render_app_cells

        cells = (cells,) if isinstance(cells, str) else tuple(cells)
        if not cells or set(cells) - {"audit", "app"}:
            raise ValueError(f"cells must name 'audit' and/or 'app', got {cells!r}")
        store = job_store if job_store is not None else JobStore()
        records = store.list_by_workspace(workspace_id)

        latest_ref = to_latest_ref(narrative_ref)
        res = self.ws_get_objects({"objects": [{"ref": latest_ref}]})
        narrative = res["data"][0]
        narrative_info = narrative["info"]
        narrative_name = narrative_info[1]
        narrative_type = narrative_info[2]
        narrative_data = narrative["data"]

        existing_cells = list(narrative_data.get("cells", []))
        intro = existing_cells[0:1]
        rest = existing_cells[1:]
        audit_cells = render_audit_cells(records) if "audit" in cells else [c for c in rest if is_audit_cell(c)]
        rest = [c for c in rest if not is_audit_cell(c)]
        if "app" in cells:
            rest = [c for c in rest if not is_kbutillib_cell(c)]
            ui_jobs = {j for j in (cell_job_id(c) for c in rest) if j}
            if get_spec is None:
                from ...kb_app_runner.nms import NMSSpecCache

                get_spec = NMSSpecCache().app_cell_spec
            app_cells = render_app_cells(
                records,
                get_spec,
                skip_job_ids=ui_jobs,
                workspace_name=narrative_info[7] if len(narrative_info) > 7 else None,
                resolve_output_upa=self._output_widget_upa,
            )
        else:
            app_cells = [c for c in rest if is_kbutillib_cell(c)]
            rest = [c for c in rest if not is_kbutillib_cell(c)]
        new_cells = intro + audit_cells + app_cells + rest

        new_data = dict(narrative_data)
        new_data["cells"] = new_cells

        data_deps = data_dependencies_from_records(records)
        # Keep the Narrative's own metadata (name, creator, ws_name, ...); only
        # the computed keys are replaced. Stale app counts are dropped first.
        obj_meta = {k: v for k, v in ((narrative_info[10] if len(narrative_info) > 10 else None) or {}).items() if not k.startswith("method.")}
        obj_meta.update(compute_narrative_meta(new_cells, data_deps))

        save_result = self.ws_client().save_objects(
            {
                "id": int(latest_ref.split("/")[0]),
                "objects": [
                    {
                        "type": narrative_type,
                        "name": narrative_name,
                        "data": new_data,
                        "meta": obj_meta,
                    }
                ],
            }
        )
        info = save_result[0]
        # object_info tuple: [0]=objid, [4]=version
        return f"{latest_ref.split('/')[0]}/{info[0]}/{info[4]}"

    def _output_widget_upa(self, widget_params: dict) -> Optional[str]:
        """The object an output widget shows, as the Narrative records it in an
        output cell (``[wsid]/objid/ver``): the widget's ``id`` (object name)
        in its ``ws``/``workspace_name`` workspace. ``None`` if not resolvable."""
        name = widget_params.get("id")
        ws = widget_params.get("ws") or widget_params.get("workspace_name")
        if not isinstance(name, str) or not ws:
            return None
        try:
            info = self.ws_client().get_object_info3({"objects": [{"ref": f"{ws}/{name}"}]})["infos"][0]
        except Exception:  # noqa: BLE001 -- the output cell is still valid without it
            return None
        return f"[{info[6]}]/{info[0]}/{info[4]}"

    def list_ws_objects(self, wsid_or_ref, type=None, include_metadata=True):
        ws_client = self.ws_client()
        done = False
        full_output = {}
        start_after = None
        while not done:
            input = {}
            if type:
                input["type"] = type
            input["includeMetadata"] = 1 if include_metadata else 0
            if isinstance(wsid_or_ref, int):
                input["ids"] = [wsid_or_ref]
                wsid_or_ref = str(wsid_or_ref)
            else:
                input["workspaces"] = [wsid_or_ref]
            if start_after:
                input["startafter"] = start_after
            output = ws_client.list_objects(input)
            # An empty page means the workspace has zero (matching)
            # objects -- nothing to paginate from, so skip the start_after
            # bookkeeping (latent bug: `output[-1]` used to IndexError on
            # a bare/type-filtered-empty workspace).
            if output:
                start_after = wsid_or_ref + "/" + str(output[-1][0])
                for item in output:
                    full_output[item[1]] = item
            if len(output) < 5000:
                done = True
        return full_output

    def process_ws_ids(self, id_or_ref, workspace=None, no_ref=False):
        objspec = {}
        if len(id_or_ref.split(";")) > 1:
            objspec["to_obj_ref_path"] = id_or_ref.split(";")[0:-1]
            id_or_ref = id_or_ref.split(";")[-1]
        if len(id_or_ref.split("/")) > 1:
            if no_ref:
                array = id_or_ref.split("/")
                workspace = array[0]
                id_or_ref = array[1]
            else:
                objspec["ref"] = id_or_ref
        if "ref" not in objspec:
            if isinstance(workspace, int):
                objspec["wsid"] = workspace
            else:
                objspec["workspace"] = workspace
            if isinstance(id_or_ref, int):
                objspec["objid"] = id_or_ref
            else:
                objspec["name"] = id_or_ref
        return objspec

    def get_object_info(self, id_or_ref, ws=None):
        ws_identities = [self.process_ws_ids(id_or_ref, ws)]
        return self.ws_client().get_object_info(ws_identities, 1)[0]

    def get_object(self, id_or_ref, ws=None):
        res = self.ws_get_objects({"objects": [self.process_ws_ids(id_or_ref, ws)]})
        if res is None:
            return None
        return res["data"][0]

    def ws_get_objects(self, args):
        tries = 0
        while tries < self.max_retry:
            try:
                return self.ws_client().get_objects2(args)
            except Exception as e:
                logger.warning(
                    "Workspace get_objects2 call failed [%s:%s - %s]. Trying again! Error: %s",
                    sys.exc_info()[0], sys.exc_info()[1], sys.exc_info()[2], str(e),
                )
                tries += 1
                time.sleep(10)
        logger.warning("get_objects2 failed after multiple tries: %s", sys.exc_info()[0])
        raise

    def wsinfo_to_ref(self, info):
        return str(info[6]) + "/" + str(info[0]) + "/" + str(info[4])

    def create_ref(self, id_or_ref, ws=None):
        if isinstance(id_or_ref, int):
            id_or_ref = str(id_or_ref)
        if len(id_or_ref.split("/")) > 1:
            return id_or_ref
        if isinstance(ws, int):
            ws = str(ws)
        return ws + "/" + id_or_ref

    def is_ref(self, ref_string: str) -> bool:
        if not isinstance(ref_string, str):
            return False
        parts = ref_string.split("/")
        if len(parts) < 2 or len(parts) > 3:
            return False
        if any(not part.strip() for part in parts):
            return False
        if len(parts) == 3:
            try:
                int(parts[2])
            except ValueError:
                return False
        return True

    def list_all_types(self, include_empty_modules: bool = False, track_provenance: bool = False) -> List[str]:
        if track_provenance:
            self.initialize_call("list_all_types", {"include_empty_modules": include_empty_modules})
        logger.info(f"Retrieving all types from workspace (include_empty_modules={include_empty_modules})")
        try:
            result = self._ws_client.list_all_types({"with_empty_modules": 1 if include_empty_modules else 0})
            type_list = []
            for module, types in result.items():
                for typename, version in types.items():
                    type_list.append(f"{module}.{typename}")
            logger.info(f"Successfully retrieved {len(type_list)} types")
            return type_list
        except Exception as e:
            raise Exception(f"Failed to list all types from workspace: {str(e)}")

    def get_type_specs(self, type_list: List[str], track_provenance: bool = False) -> Dict[str, Any]:
        if not isinstance(type_list, list):
            raise ValueError("type_list must be a list")
        if len(type_list) == 0:
            raise ValueError("type_list cannot be empty")
        if track_provenance:
            self.initialize_call("get_type_specs", {"type_list": type_list})
        logger.info(f"Retrieving type specifications for {len(type_list)} types")
        specs = {}
        try:
            for type_string in type_list:
                try:
                    type_info = self._ws_client.get_type_info(type_string)
                    specs[type_string] = type_info
                except Exception as e:
                    raise Exception(f"Failed to retrieve spec for type '{type_string}': {str(e)}")
            logger.info(f"Successfully retrieved {len(specs)} type specifications")
            return specs
        except Exception as e:
            if "Failed to retrieve spec for type" in str(e):
                raise
            else:
                raise Exception(f"Failed to retrieve type specifications: {str(e)}")

    def object_url(self, id_or_ref, ws=None):
        if ws is not None:
            return f"https://narrative.kbase.us/legacy/dataview/{ws}/{id_or_ref}"
        else:
            return f"https://narrative.kbase.us/legacy/dataview/{id_or_ref}"

    def register_typespec_dryrun(self, typespec, new_types, dryrun=True):
        print("Note: Registering new typespecs requires:")
        print("  1. Module ownership (request via request_module_ownership)")
        print("  2. Admin approval for new modules")
        print("  3. Valid KIDL syntax")
        params = {"spec": typespec, "new_types": new_types, "dryrun": 1 if dryrun else 0}
        try:
            return self._ws_client.register_typespec(params)
        except Exception as e:
            return {"error": str(e)}

    def request_module_ownership(self, module_name):
        try:
            self._ws_client.request_module_ownership(module_name)
            return {"status": "success", "message": f"Requested ownership of {module_name}"}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    def list_module_versions(self, module_name):
        try:
            return self._ws_client.list_module_versions({"mod": module_name})
        except Exception as e:
            return {"error": str(e)}

    def get_module_info(self, module_name, version=None):
        params = {"mod": module_name}
        if version:
            params["ver"] = version
        try:
            return self._ws_client.get_module_info(params)
        except Exception as e:
            return {"error": str(e)}

    def release_module(self, module_name):
        try:
            result = self._ws_client.release_module(module_name)
            return {"status": "success", "released_types": result}
        except Exception as e:
            return {"status": "error", "message": str(e)}

# Part of Odoo. See LICENSE file for full copyright and licensing details.
"""
Tools to test the uninstallation of modules.

Uninstalling deletes as much as it can and only logs what it could not delete,
so that a broken uninstallation looks like a successful one. The tools below
make the outcome observable:

* :class:`UninstallAudit` runs around an uninstallation, collects the deletions
  that failed with their cause, and lists what the uninstallation left behind;
* :class:`UninstallCase` performs actual module operations inside the
  transaction of a test, such that everything is rolled back afterwards.
"""
from __future__ import annotations

import typing
from collections import defaultdict
from contextlib import contextmanager
from unittest.mock import patch

from odoo import sql_db
from odoo.models import BaseModel
from odoo.modules.registry import Registry
from odoo.tools import SQL, config, mute_logger

from . import common
from .test_cursor import TestCursor

if typing.TYPE_CHECKING:
    from collections.abc import Collection, Iterator

    from odoo.api import Environment

# tests are not allowed to load registries, see BaseCase.setUpClass()
_registry_new = Registry.__dict__['new']

# names of the fields that store the name of a model
MODEL_NAME_FIELDS = (
    'binding_model', 'model', 'model_name', 'parent_res_model', 'render_model', 'res_model', 'res_model_name',
)


class DeletionFailure(typing.NamedTuple):
    """ An error raised by the deletion of records, and swallowed by the uninstallation. """
    model: str
    ids: tuple[int, ...]
    error: str
    constraint: str | None      # name of the violated database constraint
    table: str | None           # table that holds the violated constraint

    def __str__(self):
        cause = f"constraint {self.constraint!r} on table {self.table!r}" if self.constraint else self.error
        return f"{self.model}{self.ids}: {cause}"


class Leftover(typing.NamedTuple):
    """ Something that should not exist after the uninstallation. """
    kind: str
    name: str
    cause: str = ''

    def __str__(self):
        return f"{self.kind}: {self.name}" + (f"\n        because of {self.cause}" if self.cause else '')


class UninstallAudit:
    """ Context manager to put around the uninstallation of the given modules.
    Call :meth:`check` afterwards to get the leftovers::

        audit = UninstallAudit(env, ['stock', 'sale_stock'])
        with audit:
            ...  # uninstall
        leftovers = audit.check(new_env)

    Whatever was already wrong before the uninstallation is not reported.

    :param env: environment before the uninstallation
    :param modules: names of all the modules being uninstalled
    """

    def __init__(self, env: Environment, modules: Collection[str]):
        self.modules = sorted(modules)
        self.failures: list[DeletionFailure] = []
        self._records = dict(env.execute_query(SQL(
            "SELECT module || '.' || name, ARRAY[model, res_id::text] FROM ir_model_data WHERE module = ANY(%s)", self.modules,
        )))
        self._models = {name for name, model in env.registry.items() if not model._abstract}
        self._tables = self._get_registry_tables(env.registry)
        self._columns = set(self._get_orphan_columns(env))
        self._orphan_xmlids = set(self._get_orphan_xmlids(env))
        self._patcher = None

    def __enter__(self):
        original_exit = sql_db.Savepoint.__exit__

        def __exit__(savepoint, exc_type, exc_val, exc_tb):
            if exc_val is not None:
                self._collect_failure(exc_val, exc_tb)
            return original_exit(savepoint, exc_type, exc_val, exc_tb)

        self._patcher = patch.object(sql_db.Savepoint, '__exit__', __exit__)
        self._patcher.start()
        return self

    def __exit__(self, *args):
        self._patcher.stop()

    def _collect_failure(self, error, tb):
        """ Collect the error when it was raised by the deletion of records. """
        # the outermost call is the one made by the uninstallation; an inner
        # one may be about other records
        while tb:
            frame = tb.tb_frame
            records = frame.f_locals.get('self')
            if frame.f_code.co_name == 'unlink' and isinstance(records, BaseModel):
                diag = getattr(error, 'diag', None)
                self.failures.append(DeletionFailure(
                    model=records._name,
                    ids=records._ids,
                    error=f"{type(error).__name__}: {str(error).strip()}",
                    constraint=diag and diag.constraint_name,
                    table=diag and diag.table_name,
                ))
                return
            tb = tb.tb_next

    def get_failures(self, model: str, res_id: int) -> list[DeletionFailure]:
        """ Return the errors met when trying to delete the given record alone. """
        return [failure for failure in self.failures if failure.model == model and failure.ids == (res_id,)]

    def check(self, env: Environment, *, check_views: bool = True) -> list[Leftover]:
        """ Return what the uninstallation left behind, given an environment
        on the registry loaded after the uninstallation. """
        return [
            *self._check_modules(env),
            *self._check_records(env),
            *self._check_schema(env),
            *self._check_references(env),
            *(self._check_views(env) if check_views else ()),
        ]

    def _check_modules(self, env):
        for name, state in env.execute_query(SQL(
            "SELECT name, state FROM ir_module_module WHERE name = ANY(%s) AND state != 'uninstalled' ORDER BY name", self.modules,
        )):
            yield Leftover('module', f"{name} is {state!r}")

    def _check_records(self, env):
        """ Look for the records that still belong to the modules. """
        for xmlid, model, res_id in env.execute_query(SQL(
            "SELECT module || '.' || name, model, res_id FROM ir_model_data WHERE module = ANY(%s) ORDER BY module, name", self.modules,
        )):
            failures = self.get_failures(model, res_id)
            yield Leftover('record', xmlid, str(failures[-1]) if failures else f"an unknown reason, {model}({res_id}) did not fail to be deleted")

        # when the deletion of a record is left to the database, nobody removes its xmlids
        for xmlid in self._get_orphan_xmlids(env):
            if xmlid not in self._orphan_xmlids:
                yield Leftover('external id without record', xmlid)

    def _get_orphan_xmlids(self, env) -> Iterator[str]:
        models = env.execute_query(SQL("SELECT DISTINCT model FROM ir_model_data WHERE res_id IS NOT NULL ORDER BY model"))
        for [model] in models:
            if model not in env or env[model]._abstract or not env[model]._auto:
                continue
            for [xmlid] in env.execute_query(SQL(
                "SELECT d.module || '.' || d.name FROM ir_model_data d "
                "WHERE d.model = %s AND d.res_id IS NOT NULL AND d.module != ALL(%s) "
                "AND NOT EXISTS (SELECT 1 FROM %s r WHERE r.id = d.res_id) ORDER BY 1",
                model, self.modules, SQL.identifier(env[model]._table),
            )):
                yield xmlid

    def _get_registry_tables(self, registry) -> set[str]:
        models = [model for model in registry.values() if not model._abstract]
        return {model._table for model in models} | {
            field.relation
            for model in models
            for field in model._fields.values()
            if field.type == 'many2many' and field.store and field.relation
        }

    def _get_orphan_columns(self, env) -> Iterator[tuple[str, str]]:
        columns = defaultdict(set)
        for table, column in env.execute_query(SQL(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema",
        )):
            columns[table].add(column)
        for model in env.registry.values():
            if not model._abstract and model._auto:
                for column in sorted(columns[model._table] - set(model._fields)):
                    yield model._table, column

    def _check_schema(self, env):
        # models and fields that only the uninstalled modules know
        for [model] in env.execute_query(SQL("SELECT model FROM ir_model ORDER BY model")):
            if model in self._models and model not in env:
                yield Leftover('model', model, self._get_schema_cause('ir.model'))
        for model, name in env.execute_query(SQL("SELECT model, name FROM ir_model_fields ORDER BY model, name")):
            if model in env and name not in env[model]._fields:
                yield Leftover('field', f"{model}.{name}", self._get_schema_cause('ir.model.fields'))

        tables = self._tables - self._get_registry_tables(env.registry)
        for [table] in env.execute_query(SQL(
            "SELECT relname FROM pg_class WHERE relname = ANY(%s) AND relnamespace = current_schema::regnamespace ORDER BY relname",
            list(tables),
        )):
            yield Leftover('table', table)
        for table, column in self._get_orphan_columns(env):
            if (table, column) not in self._columns:
                yield Leftover('column', f"{table}.{column}")

    def _get_schema_cause(self, model):
        return '; '.join(str(failure) for failure in self.failures if failure.model == model and len(failure.ids) == 1)

    def _check_references(self, env):
        """ Look for records that refer to a removed model by its name. """
        removed_models = sorted(self._models - set(env.registry))
        if not removed_models:
            return
        for model in env.registry.values():
            if model._abstract or model._transient or not model._auto or model._name in ('ir.model', 'ir.model.fields'):
                continue
            for name in MODEL_NAME_FIELDS:
                field = model._fields.get(name)
                if not field or not field.store or field.type not in ('char', 'selection'):
                    continue
                for value, count in env.execute_query(SQL(
                    "SELECT %(field)s, COUNT(*) FROM %(table)s WHERE %(field)s = ANY(%(models)s) GROUP BY 1 ORDER BY 1",
                    field=SQL.identifier(name), table=SQL.identifier(model._table), models=removed_models,
                )):
                    yield Leftover('reference to a removed model', f"{count} {model._name} with {name} = {value!r}")

    def _check_views(self, env):
        """ Look for views that no longer validate. """
        for view in env['ir.ui.view'].search([('inherit_id', '=', False), ('type', '!=', 'qweb'), ('model', '!=', False)]):
            if view.model in self._models and view.model not in env:
                yield Leftover('view', f"{view.xml_id or view.key or view.id} of removed model {view.model}")
                continue
            try:
                with env.cr.savepoint(), mute_logger('odoo.addons.base.models.ir_ui_view'):
                    view._check_xml()
            except Exception as error:  # noqa: BLE001
                yield Leftover('view', view.xml_id or view.key or str(view.id), str(error).strip().splitlines()[0])


class UninstallCase(common.TransactionCase):
    """ Test case that can install and uninstall modules for real, i.e. by
    loading a new registry, inside the transaction of the test class.

    The module operations use a registry of their own, and cursors on top of
    the one of the test class: committing them releases a savepoint, and all of
    it, including the schema changes, is rolled back with the test class. The
    registry of the other tests is not touched, and is put back at the end.

    Loading a registry is what takes time. Hence prefer a single
    :meth:`uninstall` in ``setUpClass``, on data that covers many independent
    cases, with one test method per case::

        class TestUninstallFoo(UninstallCase):
            @classmethod
            def setUpClass(cls):
                super().setUpClass()
                cls.record = cls.env['foo'].create({})
                cls.audit = cls.uninstall('foo')

            def test_nothing_left(self):
                self.assertUninstalled(self.audit)

    Such a test must be ``post_install``: during an installation, the module
    being installed holds the lock that protects module operations.

    .. warning::

        After a module operation, the records created before it are bound to
        models that may no longer exist: keep ids, and browse them again.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addClassCleanup(cls._restore_registry, cls.registry)
        cls.addClassCleanup(cls._release_lock)

    @classmethod
    def _release_lock(cls):
        # the lock on module operations belongs to the session, rolling back does not release it
        cls.cr.execute("SELECT pg_advisory_unlock_all()")

    def setUp(self):
        # cleanups run in reverse order: restore the registry after the database
        self.addCleanup(self._restore_registry, self.registry)
        super().setUp()

    @classmethod
    def _restore_registry(cls, registry):
        # a failed module operation removes the registry it was loading
        if cls.registry is not registry or Registry.registries.get(registry.db_name) is not registry:
            Registry.registries[registry.db_name] = registry
            cls.registry = registry
            cls.cr.transaction.reset()

    @classmethod
    @contextmanager
    def rollback_module_operations(cls):
        """ Undo the module operations made in the block, to run several of them in one test. """
        registry = cls.registry
        savepoint = cls.cr.savepoint()
        try:
            yield
        finally:
            savepoint.close(rollback=True)
            cls._restore_registry(registry)

    @classmethod
    def _reload_registry(cls, **kwargs):
        """ Load a new registry in the transaction of the test. """
        assert not cls._registry_patched, "Module operations are not possible in registry test mode"
        cls.env.flush_all()

        def cursor(self, /, readonly=False):  # noqa: ARG001
            return TestCursor(cls.cr, common._registry_test_lock, readonly=False)

        with (
            patch.object(Registry, 'new', _registry_new),
            patch.object(Registry, 'cursor', cursor),
            patch.object(cls, '_registry_patched', True),
            # do not run the 'at_install' tests of the modules being loaded
            patch.dict(config.options, {'test_enable': False}),
        ):
            Registry.new(cls.cr.dbname, update_module=True, **kwargs)
        previous, cls.registry = cls.registry, Registry.registries[cls.cr.dbname]
        # simulate signaling like TransactionCase does on the initial registry;
        # both functions work on the current value of `cls.registry`
        cls.registry._signal_changes = previous._signal_changes
        cls.registry.get_sequences = previous.get_sequences
        cls.cr.transaction.reset()

    @classmethod
    def install(cls, *names: str):
        """ Install the given modules, and what they depend on. """
        cls._reload_registry(install_modules=names)

    @classmethod
    def uninstall(cls, *names: str) -> UninstallAudit:
        """ Uninstall the given modules, and the ones that depend on them.
        Return the corresponding audit, for :meth:`assertUninstalled`. """
        modules = cls.env['ir.module.module'].search([('name', 'in', names), ('state', '=', 'installed')])
        assert len(modules) == len(set(names)), f"Not installed: {set(names) - set(modules.mapped('name'))}"
        modules.button_uninstall()
        to_remove = modules.search([('state', '=', 'to remove')]).mapped('name')
        audit = UninstallAudit(cls.env, to_remove)
        # the failures are collected, their log is expected
        with audit, mute_logger('odoo.sql_db', 'odoo.schema'):
            cls._reload_registry()
        return audit

    def assertUninstalled(self, audit: UninstallAudit, *, known_leftovers: Collection[str] = (), **kwargs):
        """ Check that the uninstallation left nothing behind.

        :param known_leftovers: names of the leftovers that are expected; the
            ones that no longer occur make the assertion fail, too, so that the
            list does not outlive the bugs it documents
        """
        leftovers = audit.check(self.env, **kwargs)
        unexpected = [leftover for leftover in leftovers if leftover.name not in known_leftovers]
        fixed = sorted(set(known_leftovers) - {leftover.name for leftover in leftovers})
        message = []
        if unexpected:
            message += [f"Uninstalling {', '.join(audit.modules)} left:", *(f"  - {leftover}" for leftover in unexpected)]
        if fixed:
            message += ["Those known leftovers are gone, remove them from the test:", *(f"  - {name}" for name in fixed)]
        if message:
            self.fail('\n'.join(message))

    def assertDeletionBlockedBy(self, audit: UninstallAudit, model: str, res_id: int, constraint: str):
        """ Check that the record could not be deleted because of the given database constraint. """
        failures = audit.get_failures(model, res_id)
        self.assertIn(
            constraint, [failure.constraint for failure in failures],
            f"{model}({res_id}) was not blocked by {constraint!r}, failures: {[str(failure) for failure in failures]}",
        )

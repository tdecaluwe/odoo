# Part of Odoo. See LICENSE file for full copyright and licensing details.
"""
Deletion of the records of the modules being uninstalled.

The order of the deletions comes from a graph of records, built from the foreign
keys of the database rather than from the fields of the registry: the ORM ignores
the fields of the modules being uninstalled, but the database still enforces them.

Foreign keys alone do not explain why records cannot be deleted. The other
dependencies are either added to the graph, or made harmless before the deletion:

=============================== ==============================================
dependency                      treatment
=============================== ==============================================
restricting foreign key         the referring record goes first
the same, by a field being      the key no longer restricts, as the column is
removed                         about to be dropped
cascading foreign key, by a     the key no longer cascades: removing a field
field being removed             must not delete the records of other modules
rows of wizards                 deleted first, they are disposable
rules of the business           those of the other modules do not protect the
(``@api.ondelete``)             records of the modules, and those of the
                                modules protect nothing
model name and id, without key  the policy of the field is applied when the
                                table of the model is dropped
parent record of a dropped row  deleted with the row, unless it is used
code that needs the columns     second attempt with a registry without the
being dropped                   modules, once their schema is gone
=============================== ==============================================

What remains is needed by a record that does not belong to the modules.
"""
from __future__ import annotations

import heapq
import logging
import typing
from collections import defaultdict

import psycopg2

from odoo.exceptions import RedirectWarning, UserError
from odoo.tools import SQL, OrderedSet

if typing.TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable

    from odoo.api import Environment
    from odoo.models import BaseModel

    Node = tuple[str, int]      # model name, record id

_logger = logging.getLogger(__name__)

# deleted by the uninstallation itself, once the other records are gone
SCHEMA_MODELS = frozenset(('ir.model', 'ir.model.fields', 'ir.model.fields.selection', 'ir.model.constraint'))
RULE_ERRORS = (UserError, RedirectWarning)


class ForeignKey(typing.NamedTuple):
    name: str
    table: str
    column: str
    target: str     # referenced table
    ondelete: str   # pg_constraint.confdeltype: 'a', 'r', 'c', 'n' or 'd'
    required: bool


def get_foreign_keys(env: Environment) -> list[ForeignKey]:
    """ Return the foreign keys of the database to the id of another table. """
    return [ForeignKey(*row) for row in env.execute_query(SQL("""
        SELECT con.conname, src.relname, att.attname, dst.relname, con.confdeltype::text, att.attnotnull
          FROM pg_constraint con
          JOIN pg_class src ON src.oid = con.conrelid
          JOIN pg_class dst ON dst.oid = con.confrelid
          JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = con.conkey[1]
         WHERE con.contype = 'f'
           AND cardinality(con.conkey) = 1
           AND src.relnamespace = current_schema::regnamespace
      ORDER BY con.conname, src.relname
    """))]


class Uninstaller:
    """ Delete the records of modules, while their code is still loaded.

    :param env: environment of the uninstallation
    :param modules: names of the modules to uninstall now
    :param removing_modules: names of all the modules that are going to be
        uninstalled, as they are not necessarily uninstalled all at once
    :param parents: see :attr:`parents`
    """

    def __init__(
        self,
        env: Environment,
        modules: Collection[str],
        removing_modules: Collection[str] = (),
        parents: dict[str, OrderedSet[int]] | None = None,
    ):
        self.env = env
        self.modules = list(modules)
        self.removing_modules = {*modules, *removing_modules}
        self.causes: dict[Node, str] = {}
        # records without external id that only exist for the rows of a removed
        # model, like the resource of a work center
        self.parents: dict[str, OrderedSet[int]] = parents or {}

        # the records to delete, from the last to the first created, without the
        # ones that other modules know
        self.records: dict[str, OrderedSet[int]] = defaultdict(OrderedSet)
        for model, res_id in env.execute_query(SQL("""
            SELECT data.model, data.res_id
              FROM ir_model_data data
             WHERE data.module = ANY(%(modules)s)
               AND data.res_id != 0
               AND NOT EXISTS (
                    SELECT 1 FROM ir_model_data other
                     WHERE other.model = data.model
                       AND other.res_id = data.res_id
                       AND other.module != ALL(%(modules)s)
                       AND other.module != '__cloc_exclude__'
                   )
          ORDER BY data.id DESC
        """, modules=self.modules)):
            self.records[model].add(res_id)
        self.data: dict[str, OrderedSet[int]] = {
            model: ids.copy()
            for model, ids in self.records.items()
            if model not in SCHEMA_MODELS and model in env
        }

        self._load_schema()
        self._load_owned()

    # ------------------------------------------------------------
    # What belongs to the modules
    # ------------------------------------------------------------

    def _load_schema(self):
        """ Determine the tables and columns that will be dropped. """
        env = self.env
        self.models = {
            model.model
            for model in env['ir.model'].browse(self.records.get('ir.model', ())).exists()
            if model.model in env and not env[model.model]._abstract
        }
        self.tables = {env[model]._table for model in self.models}
        self.columns = set()
        field_ids = OrderedSet(self.records.get('ir.model.fields', ()))
        for ir_field in env['ir.model.fields'].browse(field_ids).exists():
            model_cls = env.registry.models.get(ir_field.model)
            field = model_cls and model_cls._fields.get(ir_field.name)
            if field and field.store and field.column_type and not model_cls._abstract:
                self.columns.add((model_cls._table, field.name))

        # A many2many table is attached to the module of one of the models that
        # inherit the field. Determine by ourselves which ones are not used by
        # any other field.
        relations = defaultdict(list)
        for model_cls in env.registry.models.values():
            if model_cls._abstract:
                continue
            for field in model_cls._fields.values():
                if field.type == 'many2many' and field.store and field.relation:
                    field_id = env['ir.model.fields']._get_ids(model_cls._name).get(field.name)
                    relations[field.relation].append(field_id in field_ids)
        self.relations = {table for table, removed in relations.items() if all(removed)}

    def _load_owned(self):
        """ Determine the records that only exist because of the modules. """
        self.owned: dict[str, set[int]] = defaultdict(set)
        for model, ids in self.env.execute_query(SQL("""
            SELECT model, array_agg(res_id)
              FROM (
                    SELECT model, res_id
                      FROM ir_model_data
                     WHERE res_id != 0
                  GROUP BY model, res_id
                    HAVING bool_and(module = ANY(%s) OR module = '__cloc_exclude__')
                   ) data
          GROUP BY model
        """, list(self.removing_modules))):
            self.owned[model].update(ids)
        for model, ids in self.parents.items():
            self.owned[model].update(ids)

        # the lines of a document belong to the document
        env = self.env
        lines = defaultdict(set)
        for model_cls in env.registry.models.values():
            if model_cls._abstract or model_cls._transient or not model_cls._auto:
                continue
            for field in model_cls._fields.values():
                if field.type != 'one2many' or not field.inverse_name or field.comodel_name not in env:
                    continue
                comodel = env[field.comodel_name]
                inverse = comodel._fields.get(field.inverse_name)
                if (
                    inverse and inverse.type == 'many2one' and inverse.store
                    and inverse.required and inverse.ondelete == 'cascade'
                    and comodel._auto and comodel._name.startswith(f'{model_cls._name}.')
                ):
                    lines[model_cls._name].add((comodel._name, inverse.name))
        todo = [(model, set(ids)) for model, ids in self.owned.items()]
        while todo:
            model, ids = todo.pop()
            for line_model, column in lines.get(model, ()):
                line_ids = {line_id for [line_id] in env.execute_query(SQL(
                    "SELECT id FROM %s WHERE %s = ANY(%s)",
                    SQL.identifier(env[line_model]._table), SQL.identifier(column), list(ids),
                ))} - self.owned[line_model]
                if line_ids:
                    self.owned[line_model] |= line_ids
                    todo.append((line_model, line_ids))

    def call_ondelete(self, func: Callable, records: BaseModel):
        """ Call the given ``@api.ondelete`` method, called by
        :meth:`~odoo.models.BaseModel.unlink`.

        The methods do more than preventing the deletion: some clean up what is
        related to the records. Therefore call them anyway, and only ignore the
        errors that are not relevant.
        """
        if func._ondelete:
            return func(records)
        module = func.__module__.split('.')[2]
        try:
            return func(records)
        except psycopg2.Error:
            raise
        except Exception as error:
            if module in self.removing_modules:
                return None
            if not isinstance(error, RULE_ERRORS):
                raise
            others = records.filtered(lambda record: record.id not in self.owned.get(records._name, ()))
            if len(others) == len(records):
                raise
            return func(others) if others else None

    # ------------------------------------------------------------
    # Before the deletion
    # ------------------------------------------------------------

    def prepare(self):
        self.env.flush_all()
        self._collect_parents()
        self._delete_transient_records()
        self._relax_foreign_keys()

    def _collect_parents(self):
        """ Find the records that the rows of the removed models delegate to. """
        env = self.env
        for model_name in sorted(self.models):
            model = env[model_name]
            if not model._auto or model._transient:
                continue
            names = set(model._inherits.values())
            if 'resource.mixin' in model._inherit_module:
                names.add('resource_id')
            for name in sorted(names):
                parent = env[model._fields[name].comodel_name]
                # those are not only created on behalf of the record
                if parent._name in ('res.partner', 'product.template') or not model._fields[name].store:
                    continue
                ids = [res_id for [res_id] in env.execute_query(SQL(
                    "SELECT DISTINCT %(field)s FROM %(table)s WHERE %(field)s IS NOT NULL",
                    field=SQL.identifier(name), table=SQL.identifier(model._table),
                ))]
                self.parents.setdefault(parent._name, OrderedSet()).update(ids)

    def _delete_transient_records(self):
        """ The rows of the wizards may refer to any record, and some of their
        computed fields read what no longer exists. """
        for model_cls in self.env.registry.models.values():
            if model_cls._transient and not model_cls._abstract and model_cls._auto:
                self.env.cr.execute(SQL("DELETE FROM %s", SQL.identifier(model_cls._table)))
        self.env.invalidate_all()

    def _relax_foreign_keys(self):
        """ Make the foreign keys that are about to be dropped harmless. They
        are not dropped now, because a dangling id crashes whatever reads it.
        """
        for key in get_foreign_keys(self.env):
            if key.ondelete not in 'rac':
                continue
            if key.table in self.tables or key.table in self.relations:
                if key.ondelete == 'c':
                    continue
                ondelete = SQL("CASCADE")
            elif (key.table, key.column) in self.columns:
                ondelete = SQL("SET NULL")
            else:
                continue
            table, column, name = map(SQL.identifier, (key.table, key.column, key.name))
            if key.required and (key.table, key.column) in self.columns and key.table not in self.tables:
                self.env.cr.execute(SQL("ALTER TABLE %s ALTER COLUMN %s DROP NOT NULL", table, column))
            self.env.cr.execute(SQL(
                "ALTER TABLE %s DROP CONSTRAINT %s, "
                "ADD CONSTRAINT %s FOREIGN KEY (%s) REFERENCES %s(id) ON DELETE %s NOT VALID",
                table, name, name, column, SQL.identifier(key.target), ondelete,
            ))

    # ------------------------------------------------------------
    # Graph
    # ------------------------------------------------------------

    def build_graph(self) -> tuple[dict[Node, set[Node]], dict[Node, str]]:
        """ Return the records that must be deleted before each record, and the
        cause for the ones that a remaining record needs. """
        env = self.env
        keys_to = defaultdict(list)
        for key in get_foreign_keys(env):
            keys_to[key.target].append(key)
        with_id = {table for [table] in env.execute_query(SQL(
            "SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema AND column_name = 'id'",
        ))}

        def linked(column, key, ids):
            return env.execute_query(SQL(
                "SELECT %(column)s, %(key)s FROM %(table)s WHERE %(key)s = ANY(%(ids)s)",
                column=SQL.identifier(column), key=SQL.identifier(key.column), table=SQL.identifier(key.table), ids=list(ids),
            ))

        # all the rows that will be deleted, directly or by cascade, with the
        # records whose deletion deletes them
        origins: dict[str, dict[int, set[Node]]] = defaultdict(lambda: defaultdict(set))
        todo = defaultdict(set)
        for model, ids in self.data.items():
            table = env[model]._table
            if table in self.tables:
                continue    # nothing prevents dropping the table
            for res_id in ids:
                origins[table][res_id].add((model, res_id))
            todo[table].update(ids)
        while todo:
            table, ids = todo.popitem()
            for key in keys_to[table]:
                if key.ondelete != 'c' or key.table not in with_id or key.table in self.tables:
                    continue
                for row_id, target_id in linked('id', key, ids):
                    if new := origins[table][target_id] - origins[key.table][row_id]:
                        origins[key.table][row_id] |= new
                        todo[key.table].add(row_id)

        before: dict[Node, set[Node]] = defaultdict(set)
        blocked: dict[Node, str] = {}

        def add_dependency(targets, referring, cause):
            for target in targets:
                if not referring:
                    blocked.setdefault(target, cause)
                elif target not in referring:
                    before[target] |= referring

        for table in list(origins):
            ids = list(origins[table])
            for key in keys_to[table]:
                if key.ondelete not in 'ra' or key.table in self.tables:
                    continue
                if key.table in with_id:
                    for row_id, target_id in linked('id', key, ids):
                        add_dependency(
                            origins[table][target_id], origins.get(key.table, {}).get(row_id),
                            f"{key.table}({row_id}) refers to it, constraint {key.name!r}",
                        )
                    continue
                # a row of a many2many table is also deleted with its other side
                for other_table, others in keys_to.items():
                    for other in others:
                        if other.table != key.table or other.column == key.column or other.ondelete != 'c':
                            continue
                        for row_id, target_id in linked(other.column, key, ids):
                            add_dependency(
                                origins[table][target_id], origins.get(other_table, {}).get(row_id),
                                f"{other_table}({row_id}) is linked to it, constraint {key.name!r}",
                            )
        return before, blocked

    def _iter_batches(self, before: dict[Node, set[Node]]) -> Iterable[list[Node]]:
        """ Order the records to delete. Among the records that are ready, the
        last created goes first: a record is often created after the ones it
        needs, including when nothing in the database says so. """
        # access rights go last, the deletion of the others may need them
        nodes = [(model, res_id) for model, ids in self.data.items() if model != 'res.groups' for res_id in ids]
        sequence = {
            node: index
            for index, node in enumerate(self.env.execute_query(SQL(
                "SELECT model, res_id FROM ir_model_data WHERE module = ANY(%s) AND res_id IS NOT NULL ORDER BY id DESC", self.modules,
            )))
        }
        # records that depend on each other are deleted together
        groups = strongly_connected_components(nodes, before)
        group_of = {node: index for index, group in enumerate(groups) for node in group}
        waiting = [0] * len(groups)
        dependents = defaultdict(set)
        for node in nodes:
            index = group_of[node]
            for other in before.get(node, ()):
                other_index = group_of.get(other, index)
                if other_index != index and index not in dependents[other_index]:
                    dependents[other_index].add(index)
                    waiting[index] += 1

        ready = []

        def push(index):
            heapq.heappush(ready, (min(sequence.get(node, 0) for node in groups[index]), index))

        def model_of(index):
            """ the model of a group of one record """
            return groups[index][0][0] if len(groups[index]) == 1 else None

        for index, count in enumerate(waiting):
            if not count:
                push(index)
        while ready:
            batch = [heapq.heappop(ready)[1]]
            model = model_of(batch[0])
            while model and ready and model_of(ready[0][1]) == model:
                batch.append(heapq.heappop(ready)[1])
            yield [node for index in batch for node in groups[index]]
            for index in batch:
                for dependent in dependents[index]:
                    waiting[dependent] -= 1
                    if not waiting[dependent]:
                        push(dependent)
        yield [('res.groups', res_id) for res_id in self.data.get('res.groups', ())]

    # ------------------------------------------------------------
    # Deletion
    # ------------------------------------------------------------

    def delete_records(self):
        """ Delete the records in the order of the graph. """
        before, blocked = self.build_graph()
        self.causes.update(blocked)
        for (model, res_id) in blocked:
            # no need to try now, see delete_leftovers()
            self.data[model].discard(res_id)
        for batch in self._iter_batches(before):
            by_model = defaultdict(list)
            for model, res_id in batch:
                by_model[model].append(res_id)
            for model, ids in by_model.items():
                self.data[model].difference_update(self.delete(self.env[model].browse(ids)))
        self._retry()

    def delete(self, records: BaseModel) -> list[int]:
        """ Delete as many of the given records as possible, and return the ids
        of the ones that no longer exist. """
        _logger.info('Deleting %s', records)
        deleted = []
        todo = [records]
        while todo:
            batch = todo.pop()
            try:
                with self.env.cr.savepoint():
                    # the deletion of other records may have deleted some of them
                    batch.exists().unlink()
                deleted.extend(batch._ids)
            except Exception as error:  # noqa: BLE001
                self.env.invalidate_all()
                if len(batch) > 1:
                    half_size = len(batch) // 2
                    todo += [batch[half_size:], batch[:half_size]]
                elif not isinstance(error, psycopg2.errors.UndefinedTable):
                    self.causes[batch._name, batch.id] = str(error).strip().replace('\n', ' ')
        return deleted

    def _retry(self):
        """ Delete the remaining records, as long as that makes others deletable. """
        remaining = None
        while (count := sum(map(len, self.data.values()))) and count != remaining:
            remaining = count
            for model, ids in self.data.items():
                if ids:
                    ids.difference_update(self.delete(self.env[model].browse(ids)))

    # ------------------------------------------------------------
    # After the deletion
    # ------------------------------------------------------------

    def clean_references(self):
        """ The rows of the removed models disappear with their table. Apply
        the policy of the fields that refer to them by model name and id. """
        env = self.env(context={**self.env.context, 'active_test': False, 'skip_res_field_check': True})
        for field in env.registry.many2one_references:
            model = env[field.model_name]
            if model._table in self.tables or not model._fields[field.model_field].store:
                continue
            for name in sorted(self.models):
                ondelete = field.ondelete(model, env[name]) if callable(field.ondelete) else field.ondelete
                if ondelete not in ('cascade', 'set null'):
                    continue
                records = model.search([(field.model_field, '=', name)])
                if not records:
                    continue
                try:
                    with env.cr.savepoint():
                        if ondelete == 'cascade':
                            records.unlink()
                        else:
                            records.write({field.name: False})
                except Exception:  # noqa: BLE001
                    env.invalidate_all()
                    _logger.warning("Could not clean %s of %s that refer to %s", field, records, name, exc_info=True)

    def drop_relations(self):
        """ Drop the many2many tables that no field uses anymore. """
        for table in sorted(self.relations):
            self.env.cr.execute(SQL("DROP TABLE IF EXISTS %s CASCADE", SQL.identifier(table)))

    def get_remaining_data(self) -> BaseModel:
        """ Return the external ids of the records that still exist. """
        ModelData = self.env['ir.model.data']
        result = ModelData.browse()
        for model, ids in self.records.items():
            if model in SCHEMA_MODELS or model in self.models or model not in self.env:
                continue
            if existing := self.env[model].browse(ids).exists():
                result += ModelData.search([
                    ('module', 'in', self.modules), ('model', '=', model), ('res_id', 'in', existing.ids),
                ])
        return result

    def delete_leftovers(self):
        """ Delete the remaining records, now that the code and the schema of
        the modules are gone. The registry must not know the modules. """
        env = self.env
        for model, ids in self.parents.items():
            if model in env:
                unused = self._filter_unused(env[model], ids)
                self.data.setdefault(model, OrderedSet()).update(unused)
        self._retry()

        for data in self.get_remaining_data():
            _logger.warning(
                "Could not delete %s(%s) %s: %s", data.model, data.res_id, data.complete_name,
                self.causes.get((data.model, data.res_id), "unknown reason"),
            )

    def _filter_unused(self, records, ids) -> OrderedSet[int]:
        env = self.env
        unused = OrderedSet(ids)
        for key in get_foreign_keys(env):
            if key.target == records._table and unused:
                unused.difference_update([res_id for [res_id] in env.execute_query(SQL(
                    "SELECT DISTINCT %(column)s FROM %(table)s WHERE %(column)s = ANY(%(ids)s)",
                    column=SQL.identifier(key.column), table=SQL.identifier(key.table), ids=list(unused),
                ))])
        return unused


def strongly_connected_components(nodes: Iterable[Node], edges: dict[Node, set[Node]]) -> list[list[Node]]:
    """ Tarjan's algorithm, without recursion. """
    index: dict[Node, int] = {}
    low: dict[Node, int] = {}
    stack, on_stack, result = [], set(), []
    for root in nodes:
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(edges.get(root, ())))]
        while work:
            node, successors = work[-1]
            for successor in successors:
                if successor not in index:
                    index[successor] = low[successor] = len(index)
                    stack.append(successor)
                    on_stack.add(successor)
                    work.append((successor, iter(edges.get(successor, ()))))
                    break
                if successor in on_stack:
                    low[node] = min(low[node], index[successor])
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == index[node]:
                    component = []
                    while not component or component[-1] != node:
                        component.append(stack.pop())
                        on_stack.discard(component[-1])
                    result.append(component)
    return result

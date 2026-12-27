/*
   sitecopy, for managing remote web sites.  Planning of updates.
   Copyright (C) 2026, Joe Orton <joe@manyfish.co.uk>

   This program is free software; you can redistribute it and/or modify
   it under the terms of the GNU General Public License as published by
   the Free Software Foundation; either version 2 of the License, or
   (at your option) any later version.

   This program is distributed in the hope that it will be useful,
   but WITHOUT ANY WARRANTY; without even the implied warranty of
   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
   GNU General Public License for more details.

   You should have received a copy of the GNU General Public License
   along with this program; if not, write to the Free Software
   Foundation, Inc., 675 Mass Ave, Cambridge, MA 02139, USA.
*/

/* A plan is built in three steps.

   1. The operations are generated from the files list, one or two
   per file which differs: plan_update_ops.  Each operation records
   the name it "claims", a name which it brings into use, and the
   name it "vacates", a name which it frees: a new directory claims
   its name, a deleted file vacates its name, and a move does both.
   This is the only step which knows what is being planned; a plan
   for another mode would generate its operations differently and
   share the rest.

   2. The names give the operations which each operation needs to be
   done before it: plan_dependencies.  An operation which claims a
   name needs the operation which creates the directory holding the
   name, and the operation which vacates the name; an operation which
   removes a directory needs the operations which vacate the names
   in it.

   3. The operations are put in an order in which each follows those
   it needs: plan_order.  No such order exists if a move needs,
   directly or not, an operation which needs the name the move
   vacates: for two files which swap names, each move needs the
   other.  Such a move is split into two moves, by way of a temporary
   name: the first only vacates, so needs nothing, and the second only
   claims.  Only a move both needs operations and is needed as an
   operation which vacates, so this is always enough.
*/

#include <config.h>

#include <sys/types.h>

#include <ctype.h>
#ifdef HAVE_STDLIB_H
#include <stdlib.h>
#endif
#ifdef HAVE_STRING_H
#include <string.h>
#endif

#include <ne_alloc.h>
#include <ne_string.h>

#include "i18n.h"
#include "sitesi.h"

/* The order in which operations are done where nothing they need
 * says otherwise. */
enum op_rank {
    rank_delete,
    rank_dirs,
    rank_move,
    rank_files,
    rank_rmdir
};

/* A name which is claimed or vacated, and the operation which does
 * so. */
struct plan_name {
    const char *key;
    struct site_op *op;
};

/* A plan being built. */
struct plan_build {
    struct site *site;
    /* Every operation. */
    struct site_op **ops;
    unsigned int nops, alloc;
    int seq;
    /* The names claimed and vacated, each ordered by name. */
    struct plan_name *claims, *vacates;
    unsigned int nclaims, nvacates;
};

/* Returns the form in which names are compared of NAME, the name
 * relative to the site root of a file of SITE, ne_malloc-allocated:
 * the name the file has on the server. */
static char *plan_key(const struct site *site, const char *name)
{
    char *key = ne_strdup(name), *p;

    if (site->lowercase) {
        for (p = key; *p; p++)
            *p = tolower((unsigned char)*p);
    }

    return key;
}

/* Returns the name of the directory holding the file named by KEY,
 * ne_malloc-allocated, or NULL if that is the site root. */
static char *key_parent(const char *key)
{
    const char *slash = strrchr(key, '/');

    return slash ? ne_strndup(key, slash - key) : NULL;
}

/* Adds an operation of the given TYPE and RANK on FILE to the plan
 * being built, with the given NAME, and FROM, which may be NULL.
 * Returns the operation. */
static struct site_op *plan_add(struct plan_build *build,
                                enum site_op_type type, enum op_rank rank,
                                struct site_file *file, const char *name,
                                const char *from)
{
    struct site_op *op = ne_calloc(sizeof *op);

    op->type = type;
    op->file = file;
    op->name = ne_strdup(name);
    op->from = from ? ne_strdup(from) : NULL;
    op->rank = rank;
    /* Directories are removed in the reverse of the order of the
     * files list, in which a directory follows the one holding it. */
    op->seq = rank == rank_rmdir ? -build->seq : build->seq;
    build->seq++;

    if (build->nops == build->alloc) {
        build->alloc = build->alloc ? build->alloc * 2 : 64;
        build->ops = ne_realloc(build->ops,
                                build->alloc * sizeof *build->ops);
    }
    build->ops[build->nops++] = op;

    return op;
}

/* Records that operation OP needs operation NEED to be done first. */
static void op_needs(struct site_op *op, struct site_op *need)
{
    /* The array is grown each time it has filled a power of two. */
    if ((op->nneeds & (op->nneeds - 1)) == 0)
        op->needs = ne_realloc(op->needs, (op->nneeds ? op->nneeds * 2 : 1)
                               * sizeof *op->needs);
    op->needs[op->nneeds++] = need;
}

/* Compares two plan_name structures by name, for qsort and bsearch. */
static int name_cmp(const void *p1, const void *p2)
{
    const struct plan_name *n1 = p1, *n2 = p2;

    return strcmp(n1->key, n2->key);
}

/* Returns the operation recorded for KEY in the COUNT names of NAMES,
 * which are ordered, or NULL if there is none. */
static struct site_op *name_find(const struct plan_name *names,
                                 unsigned int count, const char *key)
{
    struct plan_name find;
    const struct plan_name *found;

    if (count == 0)
        return NULL;
    find.key = key;
    found = bsearch(&find, names, count, sizeof find, name_cmp);

    return found ? found->op : NULL;
}

/* Returns the ordered names claimed by the operations of the plan
 * being built, or vacated by them if VACATES is non-zero, placing
 * the number of names in *COUNT; ne_malloc-allocated. */
static struct plan_name *plan_names(const struct plan_build *build,
                                    int vacates, unsigned int *count)
{
    struct plan_name *names = ne_malloc((build->nops + 1) * sizeof *names);
    unsigned int n, num = 0;

    for (n = 0; n < build->nops; n++) {
        struct site_op *op = build->ops[n];
        const char *key = vacates ? op->vacates : op->claims;

        if (key) {
            names[num].key = key;
            names[num++].op = op;
        }
    }
    qsort(names, num, sizeof *names, name_cmp);
    *count = num;

    return names;
}

/* Adds to the plan being built the operations which update the
 * remote site for FILE, which is not deleted. */
static void update_ops_present(struct plan_build *build,
                               struct site_file *file)
{
    struct site *site = build->site;
    const char *name = file->local.filename;
    struct site_op *op = NULL;

    switch (file->type) {
    case file_dir:
        if (file->diff == file_new)
            op = plan_add(build, site_op_mkdir, rank_dirs, file, name, NULL);
        else if (file->diff == file_changed)
            plan_add(build, site_op_chmod, rank_dirs, file, name, NULL);
        break;
    case file_file:
        if (file->diff == file_moved) {
            op = plan_add(build, site_op_move, rank_move, file, name,
                          file->stored.filename);
            op->vacates = plan_key(site, file->stored.filename);
        }
        else if (file->diff == file_new) {
            op = plan_add(build, site_op_transfer, rank_files, file, name,
                          NULL);
        }
        else if (file->diff == file_changed && !file->ignore) {
            if (file_contents_changed(file, site)) {
                struct site_op *del = NULL;

                /* The changed file is deleted before it is uploaded
                 * again: it keeps its name, so neither operation
                 * claims or vacates it. */
                if (site->nooverwrite)
                    del = plan_add(build, site_op_delete, rank_files, file,
                                   name, NULL);
                op = plan_add(build, site_op_transfer, rank_files, file,
                              name, NULL);
                if (del)
                    op_needs(op, del);
                op = NULL;
            }
            else if (file_perms_changed(file, site)) {
                plan_add(build, site_op_chmod, rank_files, file, name, NULL);
            }
        }
        break;
    }

    /* The operation brings the name of the file into use. */
    if (op) {
        op->claims = plan_key(site, name);
        if (op->vacates && strcmp(op->claims, op->vacates) == 0) {
            /* With lowercase, a file renamed only in the case of its
             * name still has the same name on the server: the move
             * changes nothing there, so neither brings a name into
             * use nor frees one. */
            ne_free(op->claims);
            ne_free(op->vacates);
            op->claims = op->vacates = NULL;
        }
    }
}

/* Adds to the plan being built the operation which updates the
 * remote site for FILE, which is deleted. */
static void update_ops_deleted(struct plan_build *build,
                               struct site_file *file)
{
    struct site *site = build->site;
    const char *name = file->stored.filename;
    char *key = plan_key(site, name);
    struct site_op *op;

    if (site->nodelete) {
        struct site_op *claim = name_find(build->claims, build->nclaims, key);

        /* With nodelete the item is kept on the server.  A directory
         * is kept even if another operation claims its name, so that
         * operation fails. */
        if (claim == NULL || file->type == file_dir) {
            if (claim)
                claim->error = _("A directory of this name is kept "
                                 "on the server by nodelete");
            ne_free(key);
            return;
        }

        /* Otherwise this is a file whose name another operation
         * claims, for a new directory or for a file moved there.  It
         * is deleted despite nodelete, since that operation can't be
         * done while it is there; a file changed locally is replaced
         * with nodelete likewise. */
    }

    if (file->type == file_dir)
        op = plan_add(build, site_op_rmdir, rank_rmdir, file, name, NULL);
    else
        op = plan_add(build, site_op_delete, rank_delete, file, name, NULL);
    op->vacates = key;
}

/* Adds to the plan being built the operations which update the
 * remote site, leaving the names they claim in build->claims. */
static void plan_update_ops(struct plan_build *build)
{
    struct site_file *file;

    for_each_file(file, build->site) {
        if (file->diff != file_deleted && file->diff != file_unchanged)
            update_ops_present(build, file);
    }

    /* Whether an item deleted locally is deleted from the server can
     * depend on whether its name is claimed. */
    build->claims = plan_names(build, 0, &build->nclaims);

    for_each_file(file, build->site) {
        if (file->diff == file_deleted)
            update_ops_deleted(build, file);
    }
}

/* Records which operations each operation of the plan being built
 * needs, from the names which they claim and vacate. */
static void plan_dependencies(struct plan_build *build)
{
    unsigned int n;

    for (n = 0; n < build->nops; n++) {
        struct site_op *op = build->ops[n], *other;
        char *parent;

        if (op->claims) {
            /* The directory holding the name must have been created,
             * and the name be free. */
            parent = key_parent(op->claims);
            if (parent) {
                other = name_find(build->claims, build->nclaims, parent);
                if (other && other->type == site_op_mkdir)
                    op_needs(op, other);
                ne_free(parent);
            }
            other = name_find(build->vacates, build->nvacates, op->claims);
            if (other && other != op)
                op_needs(op, other);
        }

        if (op->vacates) {
            /* The directory holding the name can't be removed until
             * the name is free. */
            parent = key_parent(op->vacates);
            if (parent) {
                other = name_find(build->vacates, build->nvacates, parent);
                if (other && other->type == site_op_rmdir)
                    op_needs(other, op);
                ne_free(parent);
            }
        }
    }
}

/* Returns the first operation which OP needs and which has not yet
 * been put in order, or NULL if there is none. */
static struct site_op *op_waits_for(const struct site_op *op)
{
    unsigned int n;

    for (n = 0; n < op->nneeds; n++) {
        if (!op->needs[n]->ordered)
            return op->needs[n];
    }

    return NULL;
}

/* Returns a temporary name for the file moved by MOVE, relative to
 * the site root and ne_malloc-allocated: in the directory holding
 * the file, or the nearest directory above it which the plan being
 * built does not remove.  Returns NULL if the name is too long. */
static char *plan_temp_name(const struct plan_build *build,
                            const struct site_op *move)
{
    const char *base = strrchr(move->vacates, '/');
    char *dir = key_parent(move->vacates), *name, *temp;
    struct site_op *other;

    base = base ? base + 1 : move->vacates;
    while (dir != NULL
           && (other = name_find(build->vacates, build->nvacates,
                                 dir)) != NULL
           && other->type == site_op_rmdir) {
        char *above = key_parent(dir);

        ne_free(dir);
        dir = above;
    }

    name = dir ? ne_concat(dir, "/", base, NULL) : ne_strdup(base);
    temp = file_temp_name(name);
    ne_free(name);
    if (dir)
        ne_free(dir);

    return temp;
}

/* Splits MOVE, an operation of the plan being built which moves a
 * file, into two: MOVE itself becomes a move to a temporary name,
 * which needs nothing, and a new operation moves the file from there
 * to its new name, needing what MOVE needed.  If there can be no
 * temporary name, MOVE becomes an operation which fails. */
static void plan_split_move(struct plan_build *build, struct site_op *move)
{
    char *temp = plan_temp_name(build, move);
    struct site_op *second;

    if (temp == NULL) {
        move->error = _("Filename too long for a temporary upload");
        move->nneeds = 0;
        return;
    }

    second = plan_add(build, site_op_move, move->rank, move->file,
                      move->name, temp);
    second->seq = move->seq;
    second->claims = move->claims;
    second->needs = move->needs;
    second->nneeds = move->nneeds;

    ne_free(move->name);
    move->name = temp;
    move->claims = NULL;
    move->needs = NULL;
    move->nneeds = 0;

    op_needs(second, move);
}

/* Called when every operation of the plan being built which is not
 * yet in order is waiting for another of them.  Some of them then
 * form a cycle, each waiting for the next and the last for the first,
 * as do the two moves of files which swap names.  Splits one move of
 * each cycle in two, by way of a temporary name, so that the first
 * half waits for nothing and the rest of the cycle can follow it. */
static void plan_break_cycles(struct plan_build *build)
{
    unsigned int n, walk = 0;

    for (n = 0; n < build->nops; n++) {
        struct site_op *op = build->ops[n];

        if (op->ordered || op->mark)
            continue;

        /* Follow what the operation needs until reaching an
         * operation already seen, which is in a cycle if it was seen
         * on this walk. */
        walk++;
        while (op != NULL && op->mark == 0) {
            op->mark = walk;
            op = op_waits_for(op);
        }

        if (op != NULL && op->mark == walk) {
            struct site_op *move = op;

            do {
                if (move->type == site_op_move && move->error == NULL)
                    break;
                move = op_waits_for(move);
            } while (move != op);

            if (move->type == site_op_move && move->error == NULL) {
                plan_split_move(build, move);
            }
            else {
                /* Not reached, since only a move can close a cycle;
                 * forget what the operation needs, so that the plan
                 * can be completed. */
                op->nneeds = 0;
            }
        }
    }

    for (n = 0; n < build->nops; n++)
        build->ops[n]->mark = 0;
}

/* Compares two pointers to operations by the order in which they are
 * done where nothing they need says otherwise, for qsort. */
static int op_cmp(const void *p1, const void *p2)
{
    const struct site_op *op1 = *(struct site_op *const *)p1;
    const struct site_op *op2 = *(struct site_op *const *)p2;

    if (op1->rank != op2->rank)
        return op1->rank - op2->rank;
    return op1->seq - op2->seq;
}

/* Puts the operations of the plan being built in an order in which
 * each follows those it needs, and otherwise by rank, and returns
 * them as a list. */
static struct site_op *plan_order(struct plan_build *build)
{
    struct site_op *head = NULL, **tail = &head;
    unsigned int n, done, left;

    do {
        /* Any operations added by breaking cycles take their places
         * by rank. */
        qsort(build->ops, build->nops, sizeof *build->ops, op_cmp);

        /* Each pass puts in order the operations which wait for
         * nothing, until none is left or a pass finds none. */
        do {
            done = left = 0;
            for (n = 0; n < build->nops; n++) {
                struct site_op *op = build->ops[n];

                if (op->ordered)
                    continue;
                if (op_waits_for(op) == NULL) {
                    op->ordered = 1;
                    *tail = op;
                    tail = &op->next;
                    done++;
                }
                else
                    left++;
            }
        } while (done > 0 && left > 0);

        if (left > 0)
            plan_break_cycles(build);
    } while (left > 0);

    return head;
}

struct site_plan *site_plan_update(struct site *site)
{
    struct plan_build build = {0};
    struct site_plan *plan = ne_calloc(sizeof *plan);

    build.site = site;
    plan_update_ops(&build);
    build.vacates = plan_names(&build, 1, &build.nvacates);
    plan_dependencies(&build);
    plan->ops = plan_order(&build);

    ne_free(build.claims);
    ne_free(build.vacates);
    if (build.ops)
        ne_free(build.ops);

    return plan;
}

void site_plan_destroy(struct site_plan *plan)
{
    struct site_op *op, *next;

    for (op = plan->ops; op != NULL; op = next) {
        next = op->next;
        ne_free(op->name);
        if (op->from)
            ne_free(op->from);
        if (op->claims)
            ne_free(op->claims);
        if (op->vacates)
            ne_free(op->vacates);
        if (op->needs)
            ne_free(op->needs);
        ne_free(op);
    }
    ne_free(plan);
}

/* GN serves Python modules through FrozenImporter. Raw resources, including
 * the stdlib's CA bundle, use the regular linked NResource registry. */

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <library/cpp/resource/resource.h>
#include <exception>
#include <new>

static PyObject *
res_count(PyObject *self, PyObject *Py_UNUSED(ignored))
{
    return PyLong_FromSize_t(NResource::Count());
}

template <bool HasOnly>
static PyObject *res_lookup(PyObject *, PyObject *arg)
{
    Py_ssize_t size;
    const char *key;
    if (PyUnicode_Check(arg)) {
        key = PyUnicode_AsUTF8AndSize(arg, &size);
        if (!key) {
            return nullptr;
        }
    } else {
        char *bytes;
        if (PyBytes_AsStringAndSize(arg, &bytes, &size) < 0) {
            return nullptr;
        }
        key = bytes;
    }
    try {
        TStringBuf name(key, static_cast<size_t>(size));
        if constexpr (HasOnly) {
            return PyBool_FromLong(NResource::Has(name));
        }
        TString value;
        if (NResource::FindExact(name, &value)) {
            return PyBytes_FromStringAndSize(value.data(), value.size());
        }
        Py_RETURN_NONE;
    } catch (const std::bad_alloc&) {
        return PyErr_NoMemory();
    } catch (const std::exception& e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return nullptr;
    }
}

static PyObject *
res_key_by_index(PyObject *, PyObject *arg)
{
    size_t index = PyLong_AsSize_t(arg);
    if (PyErr_Occurred()) {
        return nullptr;
    }
    if (index >= NResource::Count()) {
        PyErr_SetString(PyExc_IndexError, "resource index out of range");
        return nullptr;
    }
    const TStringBuf key = NResource::KeyByIndex(index);
    return PyBytes_FromStringAndSize(key.data(), key.size());
}

// GN serves resfs from the binary only (no source-tree fallback).
static PyObject *
res_prefixed_find(const char *prefix, const char *path, Py_ssize_t size)
{
    PyObject *key = PyBytes_FromString(prefix);
    PyBytes_ConcatAndDel(&key, PyBytes_FromStringAndSize(path, size));
    if (!key)
        return nullptr;
    PyObject *result = res_lookup<false>(nullptr, key);
    Py_DECREF(key);
    return result;
}

static PyObject *
res_resfs_read(PyObject *, PyObject *args, PyObject *kwds)
{
    static const char *names[] = {"path", "builtin", nullptr};
    const char *path;
    Py_ssize_t size;
    PyObject *builtin = Py_None;
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "s#|O:resfs_read", names, &path, &size, &builtin))
        return nullptr;
    if (builtin == Py_False)
        Py_RETURN_NONE;
    return res_prefixed_find("resfs/file/", path, size);
}

static PyObject *
res_resfs_src(PyObject *, PyObject *args, PyObject *kwds)
{
    static const char *names[] = {"key", "resfs_file", nullptr};
    const char *path;
    Py_ssize_t size;
    int file = 0;
    if (!PyArg_ParseTupleAndKeywords(args, kwds, "s#|p:resfs_src", names, &path, &size, &file))
        return nullptr;
    return res_prefixed_find(file ? "resfs/src/resfs/file/" : "resfs/src/", path, size);
}

static PyObject *
res_py_src_key(PyObject *self, PyObject *arg)
{
    return PyBytes_FromStringAndSize(NULL, 0);
}

static PyMethodDef res_methods[] = {
    {"count",        res_count,                                METH_NOARGS,                  NULL},
    {"find",         res_lookup<false>,                        METH_O,                       NULL},
    {"has",          res_lookup<true>,                         METH_O,                       NULL},
    {"key_by_index", res_key_by_index,                         METH_O,                       NULL},
    {"resfs_read",   _PyCFunction_CAST(res_resfs_read),        METH_VARARGS | METH_KEYWORDS, NULL},
    {"resfs_src",    _PyCFunction_CAST(res_resfs_src),         METH_VARARGS | METH_KEYWORDS, NULL},
    {"py_src_key",   res_py_src_key,                           METH_O,                       NULL},
    {NULL, NULL, 0, NULL}
};

static struct PyModuleDef res_module = {
    PyModuleDef_HEAD_INIT,
    "__res",
    NULL,
    -1,
    res_methods,
    NULL,
    NULL,
    NULL,
    NULL
};

PyMODINIT_FUNC
PyInit___res(void)
{
    return PyModule_Create(&res_module);
}

/* Registered the way library/python/runtime_py3/runtime_reg_py3.cpp does it
 * in ya: a global constructor extends the inittab before Py_Initialize, so
 * Modules/config.c stays as in upstream. */
__attribute__((constructor))
static void
res_register(void)
{
    PyImport_AppendInittab("__res", PyInit___res);
}

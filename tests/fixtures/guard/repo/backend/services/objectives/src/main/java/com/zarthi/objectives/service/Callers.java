package com.zarthi.objectives.service;

public class Callers {
    private static final String DOC_SHARED = "shared-doc";

    void a() { client.executeQueryByDocumentName(DOC_SHARED, r, X.class); }

    void b() { client.executeQueryByDocumentName(DOC_SHARED, r, Y.class); }

    void c() { client.executeQueryByDocumentName("single-doc", r, Z.class); }
}
